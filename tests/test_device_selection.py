# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""执行设备（GPU0/GPUn/CPU）选择、编码器按设备过滤与命令 GPU 参数注入测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.api.bridge import AppBridge
from src.core.planner import (
    EncodeOptions,
    build_encode_plan,
    default_device_id,
    get_device_encoder_candidates,
    normalize_device_id,
    recommended_encoder_for_device,
    resolve_device_selection,
)
from src.core.probe import MediaInfo


def _make_media(path: str = "D:/Videos/clip.mp4") -> MediaInfo:
    return MediaInfo(
        path=path,
        filename=Path(path).name,
        file_size_bytes=1024 * 1024 * 1024,
        file_size_mb=1024.0,
        duration_sec=600.0,
        width=1920,
        height=1080,
        fps=30.0,
        video_codec="h264",
        video_bitrate_kbps=10000.0,
        total_bitrate_kbps=10192.0,
        pix_fmt="yuv420p",
    )


GPUS_MIXED = [
    {"index": 0, "vendor": "amd", "vendor_index": 0, "name": "AMD Radeon RX 9070 XT"},
    {"index": 1, "vendor": "nvidia", "vendor_index": 0, "name": "NVIDIA GeForce RTX 4090"},
]

GPUS_DUAL_NVIDIA = [
    {"index": 0, "vendor": "nvidia", "vendor_index": 0, "name": "NVIDIA GeForce RTX 4090"},
    {"index": 1, "vendor": "nvidia", "vendor_index": 1, "name": "NVIDIA GeForce RTX 4080"},
]

ENCODERS_ALL = [
    "hevc_nvenc",
    "av1_nvenc",
    "h264_nvenc",
    "hevc_amf",
    "av1_amf",
    "h264_amf",
    "hevc_qsv",
    "libx265",
    "libx264",
]

GPUS_DUAL_AMD = [
    {
        "index": 0, "vendor": "amd", "vendor_index": 0, "name": "AMD Radeon RX 9070 XT",
        "pci_id": "1002:7550", "dxgi_index": 0,
    },
    {
        "index": 1, "vendor": "amd", "vendor_index": 1, "name": "AMD Radeon(TM) Graphics",
        "pci_id": "1002:13C0", "dxgi_index": 1,
    },
]

HW_SCALE_AMF = {
    "amf": {
        "available": True,
        "hwaccel": "amf",
        "hwaccel_output_format": "amf",
        "filter": "vpp_amf",
    }
}

HW_SCALE_NVENC = {
    "nvenc": {
        "available": True,
        "hwaccel": "cuda",
        "hwaccel_output_format": "cuda",
        "filter": "scale_cuda",
    }
}


class DeviceSelectionHelperTests(unittest.TestCase):
    def test_normalize_device_id(self) -> None:
        self.assertEqual(normalize_device_id("cpu"), "cpu")
        self.assertEqual(normalize_device_id(" CPU "), "cpu")
        self.assertEqual(normalize_device_id("gpu:0"), "gpu:0")
        self.assertEqual(normalize_device_id("GPU:02"), "gpu:2")
        self.assertEqual(normalize_device_id("gpu:"), "")
        self.assertEqual(normalize_device_id("npu:0"), "")
        self.assertEqual(normalize_device_id(None), "")

    def test_device_encoder_candidates_filter_by_device_vendor(self) -> None:
        self.assertEqual(
            get_device_encoder_candidates("cpu", GPUS_MIXED, ENCODERS_ALL),
            ["libx265", "libx264"],
        )
        self.assertEqual(
            get_device_encoder_candidates("gpu:0", GPUS_MIXED, ENCODERS_ALL),
            ["hevc_amf", "av1_amf", "h264_amf"],
        )
        self.assertEqual(
            get_device_encoder_candidates("gpu:1", GPUS_MIXED, ENCODERS_ALL),
            ["hevc_nvenc", "av1_nvenc", "h264_nvenc"],
        )
        self.assertEqual(get_device_encoder_candidates("gpu:9", GPUS_MIXED, ENCODERS_ALL), [])

    def test_device_encoder_candidates_respect_per_gpu_capabilities(self) -> None:
        gpus = [
            {
                "index": 0, "vendor": "amd", "vendor_index": 0, "name": "AMD Radeon RX 9070 XT",
                "dxgi_index": 0, "encoders": ["hevc_amf", "av1_amf", "h264_amf"],
            },
            {
                "index": 1, "vendor": "amd", "vendor_index": 1, "name": "AMD Radeon(TM) Graphics",
                "dxgi_index": 1, "encoders": ["hevc_amf", "h264_amf"],
            },
        ]
        self.assertEqual(
            get_device_encoder_candidates("gpu:0", gpus, ENCODERS_ALL),
            ["hevc_amf", "av1_amf", "h264_amf"],
        )
        self.assertEqual(
            get_device_encoder_candidates("gpu:1", gpus, ENCODERS_ALL),
            ["hevc_amf", "h264_amf"],
        )
        # GPU1 不支持 av1_amf：保存了 av1_amf 偏好后切到 GPU1，自动降级为该设备推荐编码器
        self.assertEqual(
            resolve_device_selection("gpu:1", "av1_amf", gpus, ENCODERS_ALL),
            ("gpu:1", "hevc_amf"),
        )
        # 未指定设备但偏好 av1_amf：优先挑选真正支持它的 GPU0，而不是按顺序落到 GPU1 再降级
        self.assertEqual(
            resolve_device_selection("", "av1_amf", gpus, ENCODERS_ALL),
            ("gpu:0", "av1_amf"),
        )
        # 所有 GPU 都没有可用编码器 → 回退 CPU
        empty = [
            {"index": 0, "vendor": "amd", "vendor_index": 0, "name": "AMD A", "encoders": []},
            {"index": 1, "vendor": "amd", "vendor_index": 1, "name": "AMD B", "encoders": []},
        ]
        self.assertEqual(
            resolve_device_selection("gpu:0", "av1_amf", empty, ["av1_amf", "libx265"]),
            ("cpu", "libx265"),
        )

    def test_build_device_select_args_shared_by_probe_and_encode(self) -> None:
        from src.core.planner import build_device_select_args

        self.assertEqual(
            build_device_select_args("amf", GPUS_DUAL_AMD[1], GPUS_DUAL_AMD)[0],
            ["-init_hw_device", "d3d11va=velo_dx:1", "-init_hw_device", "amf=velo_amf@velo_dx"],
        )
        self.assertEqual(build_device_select_args("amf", GPUS_DUAL_AMD[0], GPUS_DUAL_AMD), ([], []))
        self.assertEqual(
            build_device_select_args("nvenc", GPUS_DUAL_NVIDIA[1], GPUS_DUAL_NVIDIA),
            ([], ["-gpu", "1"]),
        )
        self.assertEqual(
            build_device_select_args(
                "qsv",
                {"index": 0, "vendor": "intel", "vendor_index": 0, "name": "QSV GPU", "dxgi_index": 2},
                [],
            ),
            (["-qsv_device", "2"], []),
        )

    def test_default_device_is_gpu0(self) -> None:
        self.assertEqual(default_device_id(GPUS_MIXED, ENCODERS_ALL), "gpu:0")
        self.assertEqual(default_device_id(GPUS_DUAL_NVIDIA, ENCODERS_ALL), "gpu:0")
        self.assertEqual(default_device_id([], ENCODERS_ALL), "cpu")
        self.assertEqual(
            recommended_encoder_for_device("gpu:1", GPUS_MIXED, ENCODERS_ALL),
            "hevc_nvenc",
        )
        self.assertEqual(recommended_encoder_for_device("cpu", GPUS_MIXED, ENCODERS_ALL), "libx265")

    def test_resolve_device_selection_rules(self) -> None:
        # 未指定设备/编码器 → 默认 GPU0 + 该卡推荐编码器
        self.assertEqual(resolve_device_selection("", "", GPUS_MIXED, ENCODERS_ALL), ("gpu:0", "hevc_amf"))
        # 仅编码器为 CPU 软编（旧偏好升级场景）→ 保留 CPU 设备与编码器
        self.assertEqual(resolve_device_selection("", "libx265", GPUS_MIXED, ENCODERS_ALL), ("cpu", "libx265"))
        # 设备为 GPU1 但编码器仍为 AMD → 切换为 GPU1 支持的 NVENC 编码器
        self.assertEqual(resolve_device_selection("gpu:1", "hevc_amf", GPUS_MIXED, ENCODERS_ALL), ("gpu:1", "hevc_nvenc"))
        # 设备为 CPU 但编码器为硬件编码 → 切换为 CPU 编码器
        self.assertEqual(resolve_device_selection("cpu", "hevc_amf", GPUS_MIXED, ENCODERS_ALL), ("cpu", "libx265"))
        # 无效 GPU 编号 → 回退默认 GPU0
        self.assertEqual(resolve_device_selection("gpu:9", "hevc_amf", GPUS_MIXED, ENCODERS_ALL), ("gpu:0", "hevc_amf"))
        # 同一厂商多卡：GPU1 选择 NVENC 编码器
        self.assertEqual(resolve_device_selection("gpu:1", "", GPUS_DUAL_NVIDIA, ENCODERS_ALL), ("gpu:1", "hevc_nvenc"))
        # 无 GPU 的机器 → CPU
        self.assertEqual(resolve_device_selection("gpu:0", "hevc_amf", [], ["libx265", "libx264"]), ("cpu", "libx265"))
        # 无 GPU 信息但硬件编码器可用（旧缓存兼容）→ 保留原编码器
        self.assertEqual(resolve_device_selection("", "hevc_qsv", [], ["hevc_qsv", "libx265"]), ("", "hevc_qsv"))


class DeviceCommandInjectionTests(unittest.TestCase):
    def test_nvenc_second_gpu_injects_gpu_flag_and_hwaccel_device(self) -> None:
        media = _make_media()
        with tempfile.TemporaryDirectory() as tmpdir:
            plan = build_encode_plan(
                media,
                EncodeOptions(
                    encoder="hevc_nvenc",
                    device="gpu:1",
                    mode="target_size",
                    target_size_pct=50.0,
                    resolution="1080p",
                    output_dir=tmpdir,
                ),
                ffmpeg_path="ffmpeg",
                hw_scale_caps=HW_SCALE_NVENC,
                gpus=GPUS_DUAL_NVIDIA,
            )
        self.assertTrue(plan.is_valid)
        self.assertEqual(plan.device, "gpu:1")
        self.assertEqual(plan.gpu_index, 1)
        cmd = plan.command
        self.assertIn("-gpu", cmd)
        self.assertEqual(cmd[cmd.index("-gpu") + 1], "1")
        self.assertIn("-hwaccel_device", cmd)
        self.assertEqual(cmd[cmd.index("-hwaccel_device") + 1], "1")
        self.assertLess(cmd.index("-hwaccel_device"), cmd.index("-i"))

    def test_nvenc_default_gpu0_keeps_command_unchanged(self) -> None:
        media = _make_media()
        with tempfile.TemporaryDirectory() as tmpdir:
            plan = build_encode_plan(
                media,
                EncodeOptions(
                    encoder="hevc_nvenc",
                    device="gpu:0",
                    mode="quality",
                    quality=24,
                    output_dir=tmpdir,
                ),
                ffmpeg_path="ffmpeg",
                gpus=GPUS_DUAL_NVIDIA,
            )
        self.assertTrue(plan.is_valid)
        self.assertEqual(plan.device, "gpu:0")
        self.assertEqual(plan.gpu_index, 0)
        self.assertNotIn("-gpu", plan.command)
        self.assertNotIn("-hwaccel_device", plan.command)

    def test_qsv_non_default_gpu_injects_qsv_device_before_input(self) -> None:
        media = _make_media()
        gpus = [
            {"index": 0, "vendor": "amd", "vendor_index": 0, "name": "AMD Radeon(TM) Graphics"},
            {"index": 1, "vendor": "intel", "vendor_index": 0, "name": "Intel(R) Arc(TM) A770 Graphics"},
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            plan = build_encode_plan(
                media,
                EncodeOptions(
                    encoder="hevc_qsv",
                    device="gpu:1",
                    mode="quality",
                    quality=24,
                    output_dir=tmpdir,
                ),
                ffmpeg_path="ffmpeg",
                gpus=gpus,
            )
        self.assertTrue(plan.is_valid)
        self.assertEqual(plan.gpu_index, 1)
        cmd = plan.command
        self.assertIn("-qsv_device", cmd)
        self.assertEqual(cmd[cmd.index("-qsv_device") + 1], "1")
        self.assertLess(cmd.index("-qsv_device"), cmd.index("-i"))

    def test_amf_non_default_gpu_injects_derived_d3d11_device(self) -> None:
        media = _make_media()
        with tempfile.TemporaryDirectory() as tmpdir:
            plan = build_encode_plan(
                media,
                EncodeOptions(
                    encoder="hevc_amf",
                    device="gpu:1",
                    mode="target_size",
                    target_size_pct=50.0,
                    resolution="720p",
                    output_dir=tmpdir,
                ),
                ffmpeg_path="ffmpeg",
                hw_scale_caps=HW_SCALE_AMF,
                gpus=GPUS_DUAL_AMD,
            )
        self.assertTrue(plan.is_valid)
        self.assertEqual(plan.device, "gpu:1")
        self.assertEqual(plan.gpu_index, 1)
        cmd = plan.command
        self.assertIn("-init_hw_device", cmd)
        init_pairs = [
            cmd[i + 1] for i, tok in enumerate(cmd) if tok == "-init_hw_device"
        ]
        self.assertIn("d3d11va=velo_dx:1", init_pairs)
        self.assertIn("amf=velo_amf@velo_dx", init_pairs)
        # 必须位于 -i 之前，且早于 -hwaccel amf
        self.assertLess(cmd.index("-init_hw_device"), cmd.index("-i"))
        self.assertLess(cmd.index("-init_hw_device"), cmd.index("-hwaccel"))

    def test_amf_default_gpu_and_missing_dxgi_index_keep_command_unchanged(self) -> None:
        media = _make_media()
        with tempfile.TemporaryDirectory() as tmpdir:
            plan_gpu0 = build_encode_plan(
                media,
                EncodeOptions(
                    encoder="hevc_amf",
                    device="gpu:0",
                    mode="quality",
                    quality=24,
                    output_dir=tmpdir,
                ),
                ffmpeg_path="ffmpeg",
                gpus=GPUS_DUAL_AMD,
            )
            plan_no_dxgi = build_encode_plan(
                media,
                EncodeOptions(
                    encoder="hevc_amf",
                    device="gpu:1",
                    mode="quality",
                    quality=24,
                    output_dir=tmpdir,
                ),
                ffmpeg_path="ffmpeg",
                # 旧缓存/未知的来源：缺少 dxgi_index 时不做派生设备注入
                gpus=[
                    {"index": 0, "vendor": "amd", "vendor_index": 0, "name": "AMD GPU 0"},
                    {"index": 1, "vendor": "amd", "vendor_index": 1, "name": "AMD GPU 1"},
                ],
            )
        for plan in (plan_gpu0, plan_no_dxgi):
            self.assertTrue(plan.is_valid)
            self.assertNotIn("-init_hw_device", plan.command)

    def _amf_cmd(self, gpus, device):  # type: ignore[no-untyped-def]
        media = _make_media()
        with tempfile.TemporaryDirectory() as tmpdir:
            plan = build_encode_plan(
                media,
                EncodeOptions(
                    encoder="hevc_amf",
                    device=device,
                    mode="quality",
                    quality=24,
                    output_dir=tmpdir,
                ),
                ffmpeg_path="ffmpeg",
                gpus=gpus,
            )
        self.assertTrue(plan.is_valid)
        return plan.command

    def test_amf_single_amd_gpu_keeps_command_simple_even_if_dxgi_index_nonzero(self) -> None:
        # 只有 1 块 AMD 显卡（Intel 核显占 DXGI 0、AMD 在 DXGI 1）：选 AMD 卡也不注入，交给 AMF 默认选卡
        gpus = [
            {"index": 0, "vendor": "intel", "vendor_index": 0, "name": "Intel(R) Graphics", "dxgi_index": 0},
            {"index": 1, "vendor": "amd", "vendor_index": 0, "name": "AMD Radeon RX 9070 XT", "dxgi_index": 1},
        ]
        self.assertNotIn("-init_hw_device", self._amf_cmd(gpus, "gpu:1"))

    def test_amf_dual_amd_skips_injection_for_default_amd_card(self) -> None:
        # DXGI 0 为 Intel 核显、两块 AMD 分列 DXGI 1/2：默认卡（AMD 中最小 DXGI）不注入，另一块注入
        gpus = [
            {"index": 0, "vendor": "amd", "vendor_index": 0, "name": "AMD GPU A", "dxgi_index": 1},
            {"index": 1, "vendor": "intel", "vendor_index": 0, "name": "Intel Graphics", "dxgi_index": 0},
            {"index": 2, "vendor": "amd", "vendor_index": 1, "name": "AMD GPU B", "dxgi_index": 2},
        ]
        self.assertNotIn("-init_hw_device", self._amf_cmd(gpus, "gpu:0"))
        cmd_other = self._amf_cmd(gpus, "gpu:2")
        self.assertIn("-init_hw_device", cmd_other)
        self.assertIn("d3d11va=velo_dx:2", cmd_other)

    def test_qsv_prefers_dxgi_index_over_global_index(self) -> None:
        media = _make_media()
        gpus = [
            {
                "index": 0, "vendor": "intel", "vendor_index": 0,
                "name": "Intel(R) Arc(TM) A770 Graphics", "dxgi_index": 2,
            },
            {"index": 1, "vendor": "amd", "vendor_index": 0, "name": "AMD Radeon(TM) Graphics", "dxgi_index": 0},
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            plan = build_encode_plan(
                media,
                EncodeOptions(
                    encoder="hevc_qsv",
                    device="gpu:0",
                    mode="quality",
                    quality=24,
                    output_dir=tmpdir,
                ),
                ffmpeg_path="ffmpeg",
                gpus=gpus,
            )
        self.assertTrue(plan.is_valid)
        cmd = plan.command
        self.assertIn("-qsv_device", cmd)
        self.assertEqual(cmd[cmd.index("-qsv_device") + 1], "2")
        self.assertLess(cmd.index("-qsv_device"), cmd.index("-i"))

    def test_cpu_device_has_no_gpu_selector_args(self) -> None:
        media = _make_media()
        with tempfile.TemporaryDirectory() as tmpdir:
            plan = build_encode_plan(
                media,
                EncodeOptions(
                    encoder="libx265",
                    device="cpu",
                    mode="quality",
                    quality=24,
                    output_dir=tmpdir,
                ),
                ffmpeg_path="ffmpeg",
                gpus=GPUS_MIXED,
            )
        self.assertTrue(plan.is_valid)
        self.assertEqual(plan.device, "cpu")
        self.assertIsNone(plan.gpu_index)
        self.assertNotIn("-gpu", plan.command)
        self.assertNotIn("-qsv_device", plan.command)
        self.assertNotIn("-hwaccel_device", plan.command)


class HardwareDxgiAssignTests(unittest.TestCase):
    def test_assign_dxgi_indices_matches_by_pci_and_name(self) -> None:
        from src.core.hardware import assign_dxgi_indices

        # DXGI 顺序与 SetupAPI 顺序相反，需按 PCI ID 对应而不是按位置
        def fake_probe(ffmpeg_path: str, adapter_index: int, timeout_sec: float, cancellation=None):
            table = {
                0: ("1002:13C0", "AMD Radeon(TM) Graphics"),
                1: ("1002:7550", "AMD Radeon RX 9070 XT"),
            }
            return table.get(adapter_index, ("", ""))

        gpus = [
            {"index": 0, "vendor": "amd", "vendor_index": 0, "name": "AMD Radeon RX 9070 XT", "pci_id": "1002:7550"},
            {"index": 1, "vendor": "amd", "vendor_index": 1, "name": "AMD Radeon(TM) Graphics", "pci_id": ""},
        ]
        with patch("src.core.hardware._probe_dxgi_adapter", side_effect=fake_probe):
            result, procs = assign_dxgi_indices(gpus, "ffmpeg")
        self.assertEqual(procs, len(gpus) + 2)
        self.assertEqual(result[0]["dxgi_index"], 1)
        # 第二项没有 PCI ID，按名称兜底匹配到 DXGI 适配器 0
        self.assertEqual(result[1]["dxgi_index"], 0)

    def test_assign_dxgi_indices_skips_when_no_gpus_or_ffmpeg(self) -> None:
        from src.core.hardware import assign_dxgi_indices

        with patch("src.core.hardware._probe_dxgi_adapter", side_effect=AssertionError("should not probe")):
            self.assertEqual(assign_dxgi_indices([], "ffmpeg"), ([], 0))
            given = [{"index": 0, "vendor": "amd", "vendor_index": 0, "name": "GPU"}]
            self.assertEqual(assign_dxgi_indices(given, ""), (given, 0))


    def test_dxgi_adapter_regex_keeps_parentheses_in_name(self) -> None:
        from src.core.hardware import _DXGI_ADAPTER_RE

        log = (
            "[D3D11VA @ 000001a] Selecting d3d11va adapter 1\n"
            "[D3D11VA @ 000001a] Using device 1002:13c0 (AMD Radeon(TM) Graphics).\n"
        )
        m = _DXGI_ADAPTER_RE.search(log)
        self.assertIsNotNone(m)
        self.assertEqual(m.group(1).upper() + ":" + m.group(2).upper(), "1002:13C0")
        self.assertEqual(m.group(3), "AMD Radeon(TM) Graphics")

    def test_is_cache_valid_invalidates_on_gpu_topology_change(self) -> None:
        from src.core import hardware as hw

        record = {
            "schema_version": hw.CACHE_SCHEMA_VERSION,
            "hw_scale": {},
            "av1_bframes": {},
            "available_encoders": ["libx265"],
            "gpus": [
                {"index": 0, "vendor": "amd", "name": "AMD Radeon RX 9070 XT", "pci_id": "1002:7550"},
                {"index": 1, "vendor": "amd", "name": "AMD Radeon(TM) Graphics", "pci_id": "1002:13C0"},
            ],
        }
        same = [dict(g) for g in record["gpus"]]
        reordered = [dict(record["gpus"][1]), dict(record["gpus"][0])]
        swapped = [
            {"index": 0, "vendor": "nvidia", "name": "NVIDIA GeForce RTX 4090", "pci_id": "10DE:2684"},
            {"index": 1, "vendor": "amd", "name": "AMD Radeon(TM) Graphics", "pci_id": "1002:13C0"},
        ]
        with patch("src.core.hardware.detect_physical_gpus", return_value=(same, 1.0, "windows_setupapi")):
            self.assertTrue(hw._is_cache_valid(record))
        with patch("src.core.hardware.detect_physical_gpus", return_value=(reordered, 1.0, "windows_setupapi")):
            self.assertFalse(hw._is_cache_valid(record))
        with patch("src.core.hardware.detect_physical_gpus", return_value=(swapped, 1.0, "windows_setupapi")):
            self.assertFalse(hw._is_cache_valid(record))
        # 枚举失败（空列表）不判定失效，避免缓存抖动
        with patch("src.core.hardware.detect_physical_gpus", return_value=([], 1.0, "setupapi_error_fallback")):
            self.assertTrue(hw._is_cache_valid(record))

    def test_is_cache_valid_legacy_record_without_gpus_stays_valid(self) -> None:
        from src.core import hardware as hw

        record = {
            "schema_version": hw.CACHE_SCHEMA_VERSION,
            "hw_scale": {},
            "av1_bframes": {},
            "available_encoders": ["libx265"],
        }
        with patch("src.core.hardware.detect_physical_gpus", side_effect=AssertionError("should not enumerate")):
            self.assertTrue(hw._is_cache_valid(record))


class HardwarePerGpuEncoderProbeTests(unittest.TestCase):
    def test_detect_hardware_records_per_gpu_encoders_and_unions_global(self) -> None:
        from src.core import hardware as hw

        gpus = [
            {
                "index": 0, "vendor": "amd", "vendor_index": 0, "name": "AMD Radeon RX 9070 XT",
                "pci_id": "1002:7550", "dxgi_index": 0,
            },
            {
                "index": 1, "vendor": "amd", "vendor_index": 1, "name": "AMD Radeon(TM) Graphics",
                "pci_id": "1002:13C0", "dxgi_index": 1,
            },
        ]
        per_gpu_calls: list[tuple[str, int, list[str]]] = []

        def fake_global_probe(ffmpeg_path, encoder, timeout_sec=8.0, cancellation=None):
            meta = hw.ENCODER_META[encoder]
            available = encoder in ("libx265", "libx264")
            return {**meta, "available": available, "elapsed_ms": 3.0, "error": "" if available else "unsupported"}

        def fake_gpu_probe(ffmpeg_path, encoder, global_args=None, encoder_args=None, timeout_sec=8.0, cancellation=None):
            args = list(global_args or [])
            gidx = 1 if "d3d11va=velo_dx:1" in args else 0
            per_gpu_calls.append((encoder, gidx, args))
            meta = hw.ENCODER_META[encoder]
            # 模拟：独显 GPU0 支持 AV1 编码，核显 GPU1 不支持
            available = True if gidx == 0 else encoder != "av1_amf"
            return {**meta, "available": available, "elapsed_ms": 5.0, "error": "" if available else "unsupported"}

        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "config.json"
            fake_ff = Path(td) / "ffmpeg.exe"
            fake_ff.write_bytes(b"fake")
            with (
                patch("src.core.hardware.resolve_binary", return_value=str(fake_ff)),
                patch("src.core.hardware._cpu_reports_avx512", return_value=(False, "windows_api")),
                patch("src.core.hardware.detect_physical_gpu_vendors", return_value=({"amd"}, 1.0, "windows_setupapi")),
                patch("src.core.hardware.detect_physical_gpus", return_value=([dict(g) for g in gpus], 1.0, "windows_setupapi")),
                patch("src.core.hardware.assign_dxgi_indices", side_effect=lambda g, *a, **k: (g, 0)),
                patch("src.core.hardware._probe_single_encoder", side_effect=fake_global_probe),
                patch("src.core.hardware._probe_single_encoder_with_args", side_effect=fake_gpu_probe),
                patch("src.core.hardware._probe_all_hw_scales", return_value=({}, 0)),
                patch("src.core.hardware._probe_all_av1_bframes", return_value=({}, 0)),
            ):
                info = hw.detect_hardware(force=True, config_path=cfg)

        # 2 张 AMD 卡 × 3 个 AMF 编码器逐卡实测；GPU1 的探测命令带派生设备参数
        self.assertEqual(len(per_gpu_calls), 6)
        self.assertIn(
            ("av1_amf", 1, ["-init_hw_device", "d3d11va=velo_dx:1", "-init_hw_device", "amf=velo_amf@velo_dx"]),
            per_gpu_calls,
        )
        self.assertEqual(info["gpus"][0]["encoders"], ["hevc_amf", "av1_amf", "h264_amf"])
        self.assertEqual(info["gpus"][1]["encoders"], ["hevc_amf", "h264_amf"])
        # 全局可用编码器取并集（GPU0 支持 av1_amf 即保留）
        self.assertIn("av1_amf", info["available_encoders"])
        details = {d["encoder"]: d for d in info["details"]}
        self.assertTrue(details["av1_amf"]["available"])
        self.assertTrue(details["hevc_amf"]["available"])

    def test_preview_plan_uses_per_gpu_encoders(self) -> None:
        bridge = AppBridge()
        gpus = [
            {
                "index": 0, "vendor": "amd", "vendor_index": 0, "name": "AMD Radeon RX 9070 XT",
                "dxgi_index": 0, "encoders": ["hevc_amf", "av1_amf", "h264_amf"],
            },
            {
                "index": 1, "vendor": "amd", "vendor_index": 1, "name": "AMD Radeon(TM) Graphics",
                "dxgi_index": 1, "encoders": ["hevc_amf", "h264_amf"],
            },
        ]
        bridge._hardware_info = {
            "recommended_encoder": "hevc_amf",
            "available_encoders": ["hevc_amf", "av1_amf", "h264_amf", "libx265", "libx264"],
            "gpus": gpus,
            "hw_scale": {},
            "av1_bframes": {},
            "cpu_avx512": False,
        }
        plan_gpu1 = bridge.preview_plan(
            None, {"encoder": "av1_amf", "device": "gpu:1", "mode": "quality", "quality": 24}
        )
        self.assertEqual(plan_gpu1["projected"]["device"], "gpu:1")
        self.assertEqual(plan_gpu1["projected"]["encoder"], "hevc_amf")
        self.assertNotIn("av1_amf", plan_gpu1["command"])
        plan_gpu0 = bridge.preview_plan(
            None, {"encoder": "av1_amf", "device": "gpu:0", "mode": "quality", "quality": 24}
        )
        self.assertEqual(plan_gpu0["projected"]["device"], "gpu:0")
        self.assertEqual(plan_gpu0["projected"]["encoder"], "av1_amf")


class BridgeDeviceNormalizationTests(unittest.TestCase):
    def _make_bridge(self) -> AppBridge:
        bridge = AppBridge()
        bridge._hardware_info = {
            "recommended_encoder": "hevc_amf",
            "available_encoders": list(ENCODERS_ALL),
            "gpus": list(GPUS_MIXED),
            "hw_scale": {},
            "av1_bframes": {},
            "cpu_avx512": False,
        }
        return bridge

    def test_preview_plan_defaults_to_gpu0_and_clamps_cpu_device(self) -> None:
        bridge = self._make_bridge()
        plan_default = bridge.preview_plan(
            None,
            {"encoder": "", "device": "", "mode": "quality", "quality": 24},
        )
        self.assertEqual(plan_default["projected"]["encoder"], "hevc_amf")
        self.assertEqual(plan_default["projected"]["device"], "gpu:0")
        self.assertEqual(plan_default["projected"]["gpu_index"], 0)

        plan_cpu = bridge.preview_plan(
            None,
            {"encoder": "hevc_amf", "device": "cpu", "mode": "quality", "quality": 24},
        )
        self.assertEqual(plan_cpu["projected"]["encoder"], "libx265")
        self.assertEqual(plan_cpu["projected"]["device"], "cpu")
        self.assertIn("libx265", plan_cpu["command"])
        self.assertNotIn("hevc_amf", plan_cpu["command"])

        plan_gpu1 = bridge.preview_plan(
            None,
            {"encoder": "libx265", "device": "gpu:1", "mode": "quality", "quality": 24},
        )
        self.assertEqual(plan_gpu1["projected"]["encoder"], "hevc_nvenc")
        self.assertEqual(plan_gpu1["projected"]["device"], "gpu:1")
        self.assertEqual(plan_gpu1["projected"]["gpu_index"], 1)

    def test_init_state_defaults_device_to_gpu0_and_filters_encoder(self) -> None:
        fake_hw = {
            "hostname": "TESTHOST",
            "recommended_encoder": "hevc_amf",
            "available_encoders": list(ENCODERS_ALL),
            "gpus": list(GPUS_MIXED),
            "hw_scale": {},
            "av1_bframes": {},
            "cpu_avx512": False,
            "probing": False,
            "from_cache": True,
            "details": [],
        }
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "config.json"
            bridge = AppBridge()
            with (
                patch("src.core.config_store.get_config_path", return_value=cfg),
                patch("src.api.bridge.load_config", return_value={"preferences": {}}),
                patch(
                    "src.api.bridge.get_hardware_cache_or_skeleton",
                    return_value=(dict(fake_hw), False, 0.5),
                ),
                patch("src.api.bridge.get_ffmpeg_info", return_value={"available": True, "probing": False}),
            ):
                init = bridge.init_state()
            self.assertEqual(init["preferences"]["device"], "gpu:0")
            self.assertEqual(init["preferences"]["encoder"], "hevc_amf")

            # 已保存 CPU 设备偏好 → 编码器限制为 CPU 编码器
            bridge2 = AppBridge()
            with (
                patch("src.core.config_store.get_config_path", return_value=cfg),
                patch("src.api.bridge.load_config", return_value={"preferences": {"device": "cpu", "encoder": "hevc_amf"}}),
                patch(
                    "src.api.bridge.get_hardware_cache_or_skeleton",
                    return_value=(dict(fake_hw), False, 0.5),
                ),
                patch("src.api.bridge.get_ffmpeg_info", return_value={"available": True, "probing": False}),
            ):
                init2 = bridge2.init_state()
            self.assertEqual(init2["preferences"]["device"], "cpu")
            self.assertEqual(init2["preferences"]["encoder"], "libx265")


if __name__ == "__main__":
    unittest.main(verbosity=2)
