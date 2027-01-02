# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""体积/码率双滑条双向计算、独立压缩目标应用及命令一致性回归测试。"""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from src.api.bridge import AppBridge, QueueTask
from src.core.planner import CONTAINER_OVERHEAD_FACTOR, EncodeOptions, build_encode_plan
from src.core.probe import AudioStreamInfo, MediaInfo
from src.core.runner import RunResult


def _make_media(
    path: str,
    *,
    size_mb: float,
    duration_sec: float,
    video_bitrate_kbps: float,
    audio_kbps: float = 192.0,
) -> MediaInfo:
    size_bytes = int(round(size_mb * 1024 * 1024))
    return MediaInfo(
        path=path,
        filename=Path(path).name,
        file_size_bytes=size_bytes,
        file_size_mb=round(size_mb, 2),
        duration_sec=duration_sec,
        width=1920,
        height=1080,
        fps=60.0,
        video_codec="h264",
        video_bitrate_kbps=video_bitrate_kbps,
        total_bitrate_kbps=video_bitrate_kbps + audio_kbps,
        pix_fmt="yuv420p",
        audio_streams=[
            AudioStreamInfo(
                index=1,
                codec="aac",
                bitrate_kbps=audio_kbps,
                channels=2,
                sample_rate=48000,
            )
        ],
    )


class DualSliderMathTests(unittest.TestCase):
    def test_sample_preview_matches_reference_values(self) -> None:
        bridge = AppBridge()
        bridge._hardware_info = {
            "recommended_encoder": "hevc_qsv",
            "available_encoders": ["hevc_qsv", "libx265"],
        }
        plan = bridge.preview_plan(
            None,
            {
                "encoder": "hevc_qsv",
                "mode": "target_size",
                "target_control": "size",
                "target_size_pct": 50.0,
                "audio_mode": "smart",
            },
        )
        self.assertTrue(plan["is_sample"])
        self.assertTrue(plan["is_valid"])
        self.assertAlmostEqual(plan["target_size_mb"], 5120.0, places=6)
        self.assertAlmostEqual(plan["target_size_pct"], 50.0, places=6)
        self.assertAlmostEqual(plan["target_video_kbps_exact"] / 1000.0, 10.99281, places=4)
        self.assertAlmostEqual(plan["target_bitrate_pct"], 47.7948, places=3)

    def test_bidirectional_full_precision_switch_has_zero_jump(self) -> None:
        media = _make_media(
            "D:/Videos/clip.mp4",
            size_mb=4096.0,
            duration_sec=1800.0,
            video_bitrate_kbps=18000.0,
            audio_kbps=192.0,
        )
        # 1) 以体积为主控 50%
        plan_size = build_encode_plan(
            media,
            EncodeOptions(
                encoder="libx265",
                mode="target_size",
                target_control="size",
                target_size_pct=50.0,
                audio_mode="smart",
            ),
            ffmpeg_path="ffmpeg",
        )
        self.assertTrue(plan_size.is_valid)
        assert plan_size.target_bitrate_pct is not None
        assert plan_size.target_size_mb is not None
        assert plan_size.target_video_kbps_exact is not None

        # 2) 切换主控为码率并继承完整精度百分比，验证体积与码率无跳变
        plan_br = build_encode_plan(
            media,
            EncodeOptions(
                encoder="libx265",
                mode="target_size",
                target_control="bitrate",
                target_bitrate_pct=plan_size.target_bitrate_pct,
                audio_mode="smart",
            ),
            ffmpeg_path="ffmpeg",
        )
        self.assertTrue(plan_br.is_valid)
        assert plan_br.target_size_mb is not None
        assert plan_br.target_size_pct is not None
        assert plan_br.target_video_kbps_exact is not None
        self.assertAlmostEqual(plan_br.target_size_mb, plan_size.target_size_mb, places=6)
        self.assertAlmostEqual(plan_br.target_size_pct, 50.0, places=6)
        self.assertAlmostEqual(plan_br.target_video_kbps_exact, plan_size.target_video_kbps_exact, places=6)
        self.assertEqual(plan_br.target_video_kbps, plan_size.target_video_kbps)

    def test_bitrate_control_excludes_audio_and_computes_projected_size(self) -> None:
        media = _make_media(
            "D:/Videos/movie.mp4",
            size_mb=10240.0,
            duration_sec=3600.0,
            video_bitrate_kbps=23000.0,
            audio_kbps=192.0,
        )
        plan = build_encode_plan(
            media,
            EncodeOptions(
                encoder="libx265",
                mode="target_size",
                target_control="bitrate",
                target_bitrate_pct=50.0,
                audio_mode="smart",
            ),
            ffmpeg_path="ffmpeg",
        )
        self.assertTrue(plan.is_valid)
        self.assertEqual(plan.target_video_kbps, 11500)
        expected_mb = ((11500.0 + 192.0) * 3600.0) / (8192.0 * CONTAINER_OVERHEAD_FACTOR)
        assert plan.target_size_mb is not None
        self.assertAlmostEqual(plan.target_size_mb, expected_mb, places=6)

    def test_low_bitrate_warning_and_invalid_size_validation(self) -> None:
        media = _make_media(
            "D:/Videos/small.mp4",
            size_mb=500.0,
            duration_sec=3600.0,
            video_bitrate_kbps=900.0,
            audio_kbps=192.0,
        )
        # 1% 体积过小，扣除音频后可用视频码率 <= 0 -> 触发错误
        plan_err = build_encode_plan(
            media,
            EncodeOptions(
                encoder="libx265",
                mode="target_size",
                target_control="size",
                target_size_pct=1.0,
                audio_mode="smart",
            ),
            ffmpeg_path="ffmpeg",
        )
        self.assertFalse(plan_err.is_valid)
        self.assertTrue(any("目标体积过小" in e for e in plan_err.errors))

        # 码率控制 30% -> 270 kbps < 500 kbps -> 触发低码率告警
        plan_warn = build_encode_plan(
            media,
            EncodeOptions(
                encoder="libx265",
                mode="target_size",
                target_control="bitrate",
                target_bitrate_pct=30.0,
                audio_mode="smart",
            ),
            ffmpeg_path="ffmpeg",
        )
        self.assertTrue(plan_warn.is_valid)
        self.assertEqual(plan_warn.target_video_kbps, 270)
        self.assertTrue(any("500 kbps" in w for w in plan_warn.warnings))


class IndependentTargetApplyTests(unittest.TestCase):
    def _make_bridge_with_two_tasks(self, tmpdir: str) -> tuple[AppBridge, QueueTask, QueueTask]:
        f1 = Path(tmpdir) / "video_a.mp4"
        f2 = Path(tmpdir) / "video_b.mp4"
        f1.write_bytes(b"A" * 1024)
        f2.write_bytes(b"B" * 1024)

        m1 = _make_media(str(f1), size_mb=2000.0, duration_sec=600.0, video_bitrate_kbps=20000.0)
        m2 = _make_media(str(f2), size_mb=4000.0, duration_sec=600.0, video_bitrate_kbps=40000.0)

        bridge = AppBridge()
        bridge._hardware_info = {
            "recommended_encoder": "libx265",
            "available_encoders": ["libx265"],
        }
        bridge._emit = lambda ev, payload: None  # type: ignore[method-assign]
        bridge.save_preferences = lambda prefs: {"ok": True, "preferences": dict(prefs)}  # type: ignore[method-assign]

        t1 = QueueTask(
            id="task_a",
            media=m1,
            custom_options={"resolution": "1080p", "audio_mode": "aac_128", "output_ext": ".mkv"},
        )
        t2 = QueueTask(
            id="task_b",
            media=m2,
            custom_options={"max_fps": 30, "encoding_preset": "slow"},
        )
        bridge._tasks.extend([t1, t2])
        return bridge, t1, t2

    def _wait_queue_idle(self, bridge: AppBridge, timeout: float = 5.0) -> None:
        deadline = time.perf_counter() + timeout
        while time.perf_counter() < deadline:
            if not bridge._queue_running:
                return
            time.sleep(0.02)
        self.fail("等待队列结束超时")

    def test_apply_target_to_task_only_updates_target_and_preserves_other_params(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            bridge, t1, t2 = self._make_bridge_with_two_tasks(tmpdir)
            res = bridge.apply_target_to_task(
                t1.id,
                {
                    "mode": "target_size",
                    "target_control": "bitrate",
                    "target_size_pct": 60.0,
                    "target_bitrate_pct": 40.0,
                    "resolution": "720p",  # 无关字段应被忽略
                },
            )
            self.assertTrue(res["ok"])
            assert t1.custom_options is not None
            # 压缩目标已更新
            self.assertEqual(t1.custom_options["mode"], "target_size")
            self.assertEqual(t1.custom_options["target_control"], "bitrate")
            self.assertAlmostEqual(t1.custom_options["target_bitrate_pct"], 40.0)
            # 其他参数完好无损
            self.assertEqual(t1.custom_options["resolution"], "1080p")
            self.assertEqual(t1.custom_options["audio_mode"], "aac_128")
            self.assertEqual(t1.custom_options["output_ext"], ".mkv")
            # 其他任务未受影响
            assert t2.custom_options is not None
            self.assertNotIn("mode", t2.custom_options)
            self.assertEqual(t2.custom_options["max_fps"], 30)

    def test_apply_target_to_all_applies_proportionally_and_preserves_non_target_params(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            bridge, t1, t2 = self._make_bridge_with_two_tasks(tmpdir)
            # 先给 t1 设一个独立目标
            bridge.apply_target_to_task(t1.id, {"mode": "quality", "quality": 20})
            self.assertEqual(t1.custom_options["mode"], "quality")  # type: ignore[index]

            # 再点击「应用到全部」50% 体积
            res = bridge.apply_target_to_all(
                {
                    "mode": "target_size",
                    "target_control": "size",
                    "target_size_pct": 50.0,
                    "target_bitrate_pct": 50.0,
                }
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["applied_count"], 2)

            # t1 的独立目标被清除以继承全局 50%，但非目标参数保留
            assert t1.custom_options is not None
            self.assertNotIn("mode", t1.custom_options)
            self.assertNotIn("quality", t1.custom_options)
            self.assertEqual(t1.custom_options["resolution"], "1080p")
            self.assertEqual(t1.custom_options["audio_mode"], "aac_128")
            self.assertEqual(t1.custom_options["output_ext"], ".mkv")

            # t2 的非目标参数同样保留
            assert t2.custom_options is not None
            self.assertEqual(t2.custom_options["max_fps"], 30)
            self.assertEqual(t2.custom_options["encoding_preset"], "slow")

            # 实际压制时：t1 (2000MB) 按 50% -> 1000MB，t2 (4000MB) 按 50% -> 2000MB，且命令与预览一致
            global_opts = {
                "encoder": "libx265",
                "mode": "target_size",
                "target_control": "size",
                "target_size_pct": 50.0,
                "target_bitrate_pct": 50.0,
                "output_dir": tmpdir,
            }
            preview_1 = bridge.preview_plan(t1.id, {**global_opts, **(t1.custom_options or {})})
            preview_2 = bridge.preview_plan(t2.id, {**global_opts, **(t2.custom_options or {})})
            self.assertAlmostEqual(preview_1["target_size_mb"], 1000.0, places=4)
            self.assertAlmostEqual(preview_2["target_size_mb"], 2000.0, places=4)

            captured_cmds: dict[str, list[str]] = {}

            def fake_run(command, duration_sec, output_path, **kwargs):
                tid = kwargs.get("task_id", "")
                captured_cmds[tid] = list(command)
                Path(output_path).write_bytes(b"X" * 512)
                return RunResult(
                    success=True,
                    cancelled=False,
                    return_code=0,
                    output_path=str(output_path),
                    output_size_bytes=512,
                    output_size_mb=0.01,
                    elapsed_sec=0.5,
                    avg_speed=10.0,
                )

            with patch.object(bridge._runner, "run", side_effect=fake_run):
                start_res = bridge.start_queue(global_opts)
                self.assertTrue(start_res["ok"])
                self._wait_queue_idle(bridge)

            self.assertAlmostEqual(t1.target_size_mb or 0.0, 1000.0, places=4)
            self.assertAlmostEqual(t2.target_size_mb or 0.0, 2000.0, places=4)
            self.assertIn(f"{preview_1['target_video_kbps']}k", captured_cmds[t1.id])
            self.assertIn(f"{preview_2['target_video_kbps']}k", captured_cmds[t2.id])
            # t1 的独立音频策略与封装扩展名在最终命令中保留
            self.assertIn("128k", captured_cmds[t1.id])
            self.assertTrue(captured_cmds[t1.id][-1].endswith(".mkv"))
            # t2 的独立帧率与编码速度在最终命令中保留
            self.assertIn("30", captured_cmds[t2.id])
            self.assertIn("slow", captured_cmds[t2.id])

    def test_quality_mode_apply_preserves_other_params(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            bridge, t1, _ = self._make_bridge_with_two_tasks(tmpdir)
            res = bridge.apply_target_to_task(t1.id, {"mode": "quality", "quality": 22})
            self.assertTrue(res["ok"])
            assert t1.custom_options is not None
            self.assertEqual(t1.custom_options["mode"], "quality")
            self.assertEqual(t1.custom_options["quality"], 22)
            self.assertEqual(t1.custom_options["resolution"], "1080p")
            self.assertEqual(t1.custom_options["audio_mode"], "aac_128")

    def test_unified_per_video_edit_and_apply_options_to_all(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            bridge, t1, t2 = self._make_bridge_with_two_tasks(tmpdir)
            # 1) 修改单个视频的封装/分辨率/体积比例，仅影响当前视频 t1，不影响 t2
            res_single = bridge.set_task_options(
                t1.id,
                {
                    "mode": "target_size",
                    "target_control": "size",
                    "target_size_pct": 60.0,
                    "resolution": "720p",
                    "output_ext": ".mkv",
                },
            )
            self.assertTrue(res_single["ok"])
            assert t1.custom_options is not None
            self.assertEqual(t1.custom_options["resolution"], "720p")
            self.assertEqual(t1.custom_options["output_ext"], ".mkv")
            self.assertAlmostEqual(t1.custom_options["target_size_pct"], 60.0)
            # t2 保持原有设置不被联动覆盖
            assert t2.custom_options is not None
            self.assertEqual(t2.custom_options["max_fps"], 30)
            self.assertNotIn("resolution", t2.custom_options)

            # 2) 点击「应用到全部」后，全部待处理视频显式写入当前参数（后续新导入视频仍保持未设置）
            res_all = bridge.apply_options_to_all(
                {
                    "mode": "target_size",
                    "target_control": "size",
                    "target_size_pct": 60.0,
                    "resolution": "720p",
                    "output_ext": ".mkv",
                }
            )
            self.assertTrue(res_all["ok"])
            self.assertEqual(res_all["applied_count"], 2)
            assert t1.custom_options is not None and t2.custom_options is not None
            self.assertEqual(t1.custom_options["resolution"], "720p")
            self.assertEqual(t2.custom_options["resolution"], "720p")
            self.assertEqual(t2.custom_options["output_ext"], ".mkv")
            self.assertAlmostEqual(t2.custom_options["target_size_pct"], 60.0)

    def test_start_queue_blocks_when_pending_task_unconfigured(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            f1 = Path(tmpdir) / "unset.mp4"
            f1.write_bytes(b"A" * 1024)
            m1 = _make_media(str(f1), size_mb=1000.0, duration_sec=600.0, video_bitrate_kbps=10000.0)

            bridge = AppBridge()
            bridge._hardware_info = {
                "recommended_encoder": "libx265",
                "available_encoders": ["libx265"],
            }
            bridge._emit = lambda ev, payload: None  # type: ignore[method-assign]
            bridge.save_preferences = lambda prefs: {"ok": True, "preferences": dict(prefs)}  # type: ignore[method-assign]

            t_unset = QueueTask(id="t_unset", media=m1, custom_options=None)
            bridge._tasks.append(t_unset)

            res_block = bridge.start_queue({"encoder": "libx265"}, require_configured=True)
            self.assertFalse(res_block["ok"])
            self.assertIn("尚未设置压缩参数", res_block["error"])

            # 配置参数后允许启动
            bridge.set_task_options(t_unset.id, {"mode": "quality", "quality": 24})
            with patch.object(
                bridge._runner,
                "run",
                return_value=RunResult(
                    success=True,
                    cancelled=False,
                    return_code=0,
                    output_path=str(Path(tmpdir) / "out.mp4"),
                    output_size_bytes=512,
                    output_size_mb=0.01,
                    elapsed_sec=0.2,
                    avg_speed=10.0,
                ),
            ):
                res_ok = bridge.start_queue(
                    {"encoder": "libx265", "output_dir": tmpdir},
                    require_configured=True,
                )
                self.assertTrue(res_ok["ok"])
                self._wait_queue_idle(bridge)
            self.assertEqual(t_unset.status, "done")


if __name__ == "__main__":
    unittest.main(verbosity=2)
