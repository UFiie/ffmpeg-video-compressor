# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""画质优先事前预警、事后体积膨胀提示、回收站删除与 AAC 64k 单声道验证测试。"""

from __future__ import annotations

import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from src.api.bridge import AppBridge, QueueTask
from src.core import get_subprocess_kwargs, resolve_binary
from src.core.planner import EncodeOptions, build_encode_plan
from src.core.probe import AudioStreamInfo, MediaInfo, probe_media
from src.core.runner import FFmpegRunner, RunResult


def _make_meeting_media(path: str = "D:/Videos/meeting.mp4") -> MediaInfo:
    """复现 1.5 小时 2160x1080 127kbps 低码率会议录屏样本。"""
    size_bytes = int(167.87 * 1024 * 1024)
    return MediaInfo(
        path=path,
        filename=Path(path).name,
        file_size_bytes=size_bytes,
        file_size_mb=167.87,
        duration_sec=5441.0,
        width=2160,
        height=1080,
        fps=30.3,
        video_codec="h264",
        video_bitrate_kbps=127.0,
        total_bitrate_kbps=253.0,
        pix_fmt="yuv420p",
        audio_streams=[
            AudioStreamInfo(
                index=1,
                codec="aac",
                bitrate_kbps=126.0,
                channels=1,
                sample_rate=48000,
            )
        ],
    )


def _make_high_bitrate_media(path: str = "D:/Videos/high.mp4") -> MediaInfo:
    """高码率 1080p60 样本（约 23 Mbps）。"""
    size_bytes = 10 * 1024 * 1024 * 1024
    return MediaInfo(
        path=path,
        filename=Path(path).name,
        file_size_bytes=size_bytes,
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


class PlannerWarningsAndAudioTests(unittest.TestCase):
    def test_low_bitrate_quality_q14_triggers_high_inflation_warning(self) -> None:
        media = _make_meeting_media()
        plan = build_encode_plan(
            media,
            EncodeOptions(encoder="libx265", mode="quality", quality=14, audio_mode="smart"),
            ffmpeg_path="ffmpeg",
        )
        self.assertTrue(plan.is_valid)
        self.assertEqual(len(plan.warnings), 1)
        self.assertIn("高膨胀风险", plan.warnings[0])
        self.assertIn("127 kbps", plan.warnings[0])
        self.assertIn("Q14", plan.warnings[0])

    def test_low_bitrate_quality_q28_no_inflation_warning(self) -> None:
        media = _make_meeting_media()
        plan = build_encode_plan(
            media,
            EncodeOptions(encoder="libx265", mode="quality", quality=28, audio_mode="smart"),
            ffmpeg_path="ffmpeg",
        )
        self.assertEqual(plan.warnings, [])

    def test_high_bitrate_quality_q24_clean_and_q14_near_lossless_warning(self) -> None:
        media = _make_high_bitrate_media()
        plan_24 = build_encode_plan(
            media,
            EncodeOptions(encoder="libx265", mode="quality", quality=24),
            ffmpeg_path="ffmpeg",
        )
        self.assertEqual(plan_24.warnings, [])

        plan_14 = build_encode_plan(
            media,
            EncodeOptions(encoder="libx265", mode="quality", quality=14),
            ffmpeg_path="ffmpeg",
        )
        self.assertEqual(len(plan_14.warnings), 1)
        self.assertIn("近无损档位", plan_14.warnings[0])

    def test_audio_upscale_warning_rules(self) -> None:
        media = _make_meeting_media()  # AAC 126k
        plan_192 = build_encode_plan(
            media,
            EncodeOptions(encoder="libx265", mode="quality", quality=28, audio_mode="aac_192"),
            ffmpeg_path="ffmpeg",
        )
        self.assertTrue(any("音频体积提示" in w for w in plan_192.warnings))

        # 126k -> 128k 差值极小，不误报
        plan_128 = build_encode_plan(
            media,
            EncodeOptions(encoder="libx265", mode="quality", quality=28, audio_mode="aac_128"),
            ffmpeg_path="ffmpeg",
        )
        self.assertFalse(any("音频体积提示" in w for w in plan_128.warnings))

        # 126k -> 64k 属于降码率，不报警
        plan_64 = build_encode_plan(
            media,
            EncodeOptions(encoder="libx265", mode="quality", quality=28, audio_mode="aac_64"),
            ffmpeg_path="ffmpeg",
        )
        self.assertFalse(any("音频体积提示" in w for w in plan_64.warnings))

        # Opus 48k -> AAC 64k 触发音频体积提示
        media_low_audio = _make_meeting_media()
        media_low_audio.audio_streams[0] = AudioStreamInfo(
            index=1, codec="opus", bitrate_kbps=48.0, channels=1, sample_rate=48000
        )
        plan_low_64 = build_encode_plan(
            media_low_audio,
            EncodeOptions(encoder="libx265", mode="quality", quality=28, audio_mode="aac_64"),
            ffmpeg_path="ffmpeg",
        )
        self.assertTrue(any("音频体积提示" in w for w in plan_low_64.warnings))

    def test_aac_64_command_and_target_size_budget(self) -> None:
        media = _make_meeting_media()
        plan_64 = build_encode_plan(
            media,
            EncodeOptions(
                encoder="libx265",
                mode="target_size",
                target_size_mb=100.0,
                audio_mode="aac_64",
            ),
            ffmpeg_path="ffmpeg",
        )
        plan_128 = build_encode_plan(
            media,
            EncodeOptions(
                encoder="libx265",
                mode="target_size",
                target_size_mb=100.0,
                audio_mode="aac_128",
            ),
            ffmpeg_path="ffmpeg",
        )
        self.assertEqual(plan_64.audio_kbps, 64.0)
        self.assertEqual(plan_64.audio_strategy, "transcode (aac 64k mono)")
        idx = plan_64.command.index("-c:a")
        self.assertEqual(plan_64.command[idx : idx + 6], ["-c:a", "aac", "-b:a", "64k", "-ac", "1"])
        assert plan_64.target_video_kbps is not None and plan_128.target_video_kbps is not None
        self.assertEqual(plan_64.target_video_kbps - plan_128.target_video_kbps, 64)

    def test_aac_64_mono_real_ffmpeg_encode(self) -> None:
        ffmpeg = resolve_binary("ffmpeg")
        with tempfile.TemporaryDirectory() as tmpdir:
            src = Path(tmpdir) / "stereo_sample.mp4"
            cmd_gen = [
                ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=320x180:rate=24:duration=2",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:sample_rate=48000:duration=2",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-c:a",
                "aac",
                "-b:a",
                "128k",
                "-ac",
                "2",
                "-shortest",
                str(src),
            ]
            proc = subprocess.run(
                cmd_gen,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                **get_subprocess_kwargs(),
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)

            media = probe_media(src)
            self.assertIsNotNone(media.primary_audio)
            assert media.primary_audio is not None
            self.assertEqual(media.primary_audio.channels, 2)

            plan = build_encode_plan(
                media,
                EncodeOptions(
                    encoder="libx264",
                    mode="quality",
                    quality=28,
                    audio_mode="aac_64",
                    output_dir=tmpdir,
                ),
            )
            runner = FFmpegRunner()
            res = runner.run(
                command=plan.command,
                duration_sec=media.duration_sec,
                output_path=plan.output_path,
            )
            self.assertTrue(res.success, res.error_message)

            out_media = probe_media(plan.output_path)
            self.assertIsNotNone(out_media.primary_audio)
            assert out_media.primary_audio is not None
            self.assertEqual(out_media.primary_audio.codec, "aac")
            self.assertEqual(out_media.primary_audio.channels, 1)
            self.assertLess(out_media.primary_audio.bitrate_kbps, 90.0)


class BridgeInflationAndDeleteTests(unittest.TestCase):
    def _wait_queue_idle(self, bridge: AppBridge, timeout: float = 5.0) -> None:
        deadline = time.perf_counter() + timeout
        while time.perf_counter() < deadline:
            if not bridge._queue_running:
                return
            time.sleep(0.02)
        self.fail("等待队列结束超时")

    def test_post_encode_inflation_tracking_and_recycle_bin_delete(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            src_file = Path(tmpdir) / "meeting.mp4"
            src_bytes = 1024 * 1024  # 1 MB
            src_file.write_bytes(b"A" * src_bytes)

            media = _make_meeting_media(str(src_file))
            media.file_size_bytes = src_bytes
            media.file_size_mb = 1.0

            bridge = AppBridge()
            bridge._hardware_info = {
                "recommended_encoder": "libx265",
                "available_encoders": ["libx265"],
            }
            events: list[tuple[str, dict]] = []
            bridge._emit = lambda ev, payload: events.append((ev, payload))  # type: ignore[method-assign]
            bridge.save_preferences = lambda prefs: {"ok": True}  # type: ignore[method-assign]

            task = QueueTask(id="t_inflate", media=media)
            bridge._tasks.append(task)

            out_bytes = int(src_bytes * 1.811)

            def fake_run(command, duration_sec, output_path, **kwargs):
                Path(output_path).write_bytes(b"B" * out_bytes)
                return RunResult(
                    success=True,
                    cancelled=False,
                    return_code=0,
                    output_path=str(output_path),
                    output_size_bytes=out_bytes,
                    output_size_mb=round(out_bytes / (1024 * 1024), 2),
                    elapsed_sec=1.2,
                    avg_speed=5.0,
                )

            with patch.object(bridge._runner, "run", side_effect=fake_run):
                res = bridge.start_queue(
                    {"encoder": "libx265", "mode": "quality", "quality": 14, "output_dir": tmpdir}
                )
                self.assertTrue(res["ok"])
                self._wait_queue_idle(bridge)

            self.assertEqual(task.status, "done")
            self.assertTrue(task.size_inflated)
            self.assertAlmostEqual(task.size_change_pct or 0.0, 81.1, places=1)
            self.assertFalse(task.output_deleted)
            self.assertTrue(Path(task.output_path).exists())

            warn_notices = [
                payload for ev, payload in events if ev == "task_notice" and payload.get("level") == "warn"
            ]
            self.assertEqual(len(warn_notices), 1)
            self.assertIn("压制后体积增大", warn_notices[0]["message"])

            del_res = bridge.delete_output_file(task.id)
            self.assertTrue(del_res["ok"], del_res)
            if os.name == "nt":
                self.assertTrue(del_res["recycled"])
            self.assertFalse(Path(task.output_path).exists())
            self.assertTrue(src_file.exists())
            self.assertTrue(task.output_deleted)

            # 重新排队时应重置膨胀与删除标记
            bridge.retry_task(task.id)
            self.assertEqual(task.status, "pending")
            self.assertFalse(task.size_inflated)
            self.assertIsNone(task.size_change_pct)
            self.assertFalse(task.output_deleted)

    def test_post_encode_shrink_not_marked_inflated(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            src_file = Path(tmpdir) / "normal.mp4"
            src_bytes = 2 * 1024 * 1024
            src_file.write_bytes(b"A" * src_bytes)

            media = _make_high_bitrate_media(str(src_file))
            media.file_size_bytes = src_bytes
            media.file_size_mb = 2.0

            bridge = AppBridge()
            bridge._hardware_info = {
                "recommended_encoder": "libx265",
                "available_encoders": ["libx265"],
            }
            events: list[tuple[str, dict]] = []
            bridge._emit = lambda ev, payload: events.append((ev, payload))  # type: ignore[method-assign]
            bridge.save_preferences = lambda prefs: {"ok": True}  # type: ignore[method-assign]

            task = QueueTask(id="t_shrink", media=media)
            bridge._tasks.append(task)

            out_bytes = 1 * 1024 * 1024

            def fake_run(command, duration_sec, output_path, **kwargs):
                Path(output_path).write_bytes(b"B" * out_bytes)
                return RunResult(
                    success=True,
                    cancelled=False,
                    return_code=0,
                    output_path=str(output_path),
                    output_size_bytes=out_bytes,
                    output_size_mb=1.0,
                    elapsed_sec=1.0,
                    avg_speed=6.0,
                )

            with patch.object(bridge._runner, "run", side_effect=fake_run):
                bridge.start_queue(
                    {"encoder": "libx265", "mode": "quality", "quality": 24, "output_dir": tmpdir}
                )
                self._wait_queue_idle(bridge)

            self.assertEqual(task.status, "done")
            self.assertFalse(task.size_inflated)
            self.assertEqual(task.size_change_pct, -50.0)
            warn_notices = [
                payload for ev, payload in events if ev == "task_notice" and payload.get("level") == "warn"
            ]
            self.assertEqual(warn_notices, [])

    def test_delete_output_blocks_same_path_as_source(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            src_file = Path(tmpdir) / "source.mp4"
            src_file.write_bytes(b"ORIGINAL")

            media = _make_meeting_media(str(src_file))
            bridge = AppBridge()
            task = QueueTask(
                id="t_guard",
                media=media,
                status="done",
                output_path=str(src_file),
                size_inflated=True,
            )
            bridge._tasks.append(task)

            res = bridge.delete_output_file(task.id)
            self.assertFalse(res["ok"])
            self.assertIn("安全保护", res["error"])
            self.assertTrue(src_file.exists())
            self.assertFalse(task.output_deleted)

    def test_output_path_auto_increments_without_overwriting(self) -> None:
        import re

        with tempfile.TemporaryDirectory() as tmpdir:
            src_file = Path(tmpdir) / "video1.mp4"
            src_file.write_bytes(b"SRC")
            media = _make_high_bitrate_media(str(src_file))

            # 验证三种编码器简称与时间戳格式（源文件名_编码方式_YYYYMMDD_HHMM）
            for enc, tag in (("hevc_qsv", "hevc"), ("av1_nvenc", "av1"), ("libx264", "h.264")):
                p = build_encode_plan(
                    media,
                    EncodeOptions(encoder=enc, mode="quality", quality=24, output_dir=tmpdir),
                    ffmpeg_path="ffmpeg",
                )
                self.assertRegex(
                    Path(p.output_path).name,
                    rf"^video1_{re.escape(tag)}_\d{{8}}_\d{{4}}\.mp4$",
                )

            opts = EncodeOptions(encoder="libx265", mode="quality", quality=24, output_dir=tmpdir)
            plan0 = build_encode_plan(media, opts, ffmpeg_path="ffmpeg")
            out0 = Path(plan0.output_path)
            stem0 = out0.stem

            # 同分钟内已存在同名文件时自动递增为 ... (1).mp4
            out0.write_bytes(b"RUN1")
            plan1 = build_encode_plan(media, opts, ffmpeg_path="ffmpeg")
            out1 = Path(plan1.output_path)
            self.assertEqual(out1.name, f"{stem0} (1).mp4")

            # 并发占位或文件已存在时继续递增为 ... (2).mp4
            plan2 = build_encode_plan(
                media, opts, ffmpeg_path="ffmpeg", reserved_output_paths={str(out1)}
            )
            self.assertEqual(Path(plan2.output_path).name, f"{stem0} (2).mp4")


if __name__ == "__main__":
    unittest.main(verbosity=2)
