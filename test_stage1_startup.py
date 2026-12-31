# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""第一阶段（基础设施与核心启动性能优化）自动化单元测试。"""

from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from src.api.bridge import AppBridge
from src.core.config_store import load_config, save_config, update_config_section
from src.core.hardware import (
    AVX512_PROBE_LOGIC_VERSION,
    CACHE_SCHEMA_VERSION,
    ENCODER_SPECS,
    ProbeCancellation,
    ProbeCancelledError,
    detect_hardware,
    get_binary_fingerprint,
    get_hardware_cache_or_skeleton,
    invalidate_hardware_cache,
)
from src.core.updater import get_ffmpeg_info, invalidate_ffmpeg_version_cache


class ConfigStoreConcurrencyTests(unittest.TestCase):
    def test_concurrent_section_updates_do_not_clobber_each_other(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "config.json"
            errors: list[Exception] = []

            def _write_prefs() -> None:
                try:
                    for i in range(40):
                        update_config_section(
                            "preferences",
                            lambda sec, idx=i: sec.update({"theme": "dark" if idx % 2 else "light", "seq": idx}),
                            config_path=cfg,
                        )
                except Exception as exc:
                    errors.append(exc)

            def _write_hosts() -> None:
                try:
                    for i in range(40):
                        update_config_section(
                            "hosts",
                            lambda sec, idx=i: sec.update({f"host_{idx % 4}": {"seq": idx}}),
                            config_path=cfg,
                        )
                except Exception as exc:
                    errors.append(exc)

            t1 = threading.Thread(target=_write_prefs)
            t2 = threading.Thread(target=_write_hosts)
            t1.start()
            t2.start()
            t1.join()
            t2.join()

            self.assertEqual(errors, [])
            data = load_config(cfg)
            self.assertEqual(data["preferences"]["seq"], 39)
            self.assertEqual(len(data["hosts"]), 4)
            # 确认无残留临时文件
            leftovers = [p for p in Path(td).iterdir() if p.name.endswith(".tmp")]
            self.assertEqual(leftovers, [])

    def test_corrupt_config_recovers_and_creates_backup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "config.json"
            cfg.write_text("{broken json!!!", encoding="utf-8")

            self.assertEqual(load_config(cfg), {})

            update_config_section(
                "preferences",
                lambda sec: sec.update({"theme": "dark"}),
                config_path=cfg,
            )
            repaired = load_config(cfg)
            self.assertEqual(repaired["preferences"]["theme"], "dark")
            backups = list(Path(td).glob("config.json.corrupt.*"))
            self.assertGreaterEqual(len(backups), 1)


class HardwarePrefilterAndAvx512CacheTests(unittest.TestCase):
    def _make_fake_bin(self, td: str, name: str = "ffmpeg.exe", content: bytes = b"fake-bin") -> Path:
        p = Path(td) / name
        p.write_bytes(content)
        return p

    def test_gpu_vendor_prefilter_skips_absent_vendors_and_probes_present_independently(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "config.json"
            fake_ff = self._make_fake_bin(td)
            probed_encoders: list[str] = []

            def _fake_probe_enc(ffmpeg_path: str, encoder: str, timeout_sec: float = 8.0, cancellation=None):
                probed_encoders.append(encoder)
                avail = encoder in ("hevc_intel", "hevc_qsv", "h264_qsv", "libx265", "libx264")
                return {
                    "encoder": encoder,
                    "vendor": next(v for e, v, _, _ in ENCODER_SPECS if e == encoder),
                    "codec": next(c for e, _, c, _ in ENCODER_SPECS if e == encoder),
                    "is_hardware": next(h for e, _, _, h in ENCODER_SPECS if e == encoder),
                    "available": avail,
                    "elapsed_ms": 12.0,
                    "error": "" if avail else "unsupported",
                }

            with (
                patch("src.core.hardware.resolve_binary", return_value=str(fake_ff)),
                patch("src.core.hardware._cpu_reports_avx512", return_value=(False, "windows_api")),
                patch("src.core.hardware.detect_physical_gpu_vendors", return_value=({"intel"}, 1.5, "windows_setupapi")),
                patch("src.core.hardware._probe_single_encoder", side_effect=_fake_probe_enc),
                patch("src.core.hardware._probe_all_hw_scales", return_value=({}, 0)),
                patch("src.core.hardware._probe_all_av1_bframes", return_value=({}, 0)),
            ):
                hw = detect_hardware(force=True, config_path=cfg)

            # 仅探测 intel (3) + cpu (2) = 5 个；6 个 nvidia/amd 跳过但仍在 details 中保留
            self.assertEqual(set(probed_encoders), {"hevc_qsv", "av1_qsv", "h264_qsv", "libx265", "libx264"})
            self.assertEqual(len(hw["details"]), len(ENCODER_SPECS))
            skipped = [d for d in hw["details"] if d.get("skipped")]
            self.assertEqual(len(skipped), 6)
            # 确认 av1_qsv 未因 hevc_qsv 可用而被错误推断为可用
            self.assertNotIn("av1_qsv", hw["available_encoders"])
            self.assertIn("hevc_qsv", hw["available_encoders"])

    def test_gpu_vendor_prefilter_fallback_probes_all_when_enum_returns_none(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "config.json"
            fake_ff = self._make_fake_bin(td)
            probed_encoders: list[str] = []

            def _fake_probe_enc(ffmpeg_path: str, encoder: str, timeout_sec: float = 8.0, cancellation=None):
                probed_encoders.append(encoder)
                return {
                    "encoder": encoder,
                    "vendor": next(v for e, v, _, _ in ENCODER_SPECS if e == encoder),
                    "codec": next(c for e, _, c, _ in ENCODER_SPECS if e == encoder),
                    "is_hardware": next(h for e, _, _, h in ENCODER_SPECS if e == encoder),
                    "available": encoder in ("libx265", "libx264"),
                    "elapsed_ms": 5.0,
                    "error": "",
                }

            with (
                patch("src.core.hardware.resolve_binary", return_value=str(fake_ff)),
                patch("src.core.hardware._cpu_reports_avx512", return_value=(False, "windows_api")),
                patch("src.core.hardware.detect_physical_gpu_vendors", return_value=(None, 1.0, "setupapi_empty_fallback")),
                patch("src.core.hardware._probe_single_encoder", side_effect=_fake_probe_enc),
                patch("src.core.hardware._probe_all_hw_scales", return_value=({}, 0)),
                patch("src.core.hardware._probe_all_av1_bframes", return_value=({}, 0)),
            ):
                detect_hardware(force=True, config_path=cfg)

            self.assertEqual(len(probed_encoders), len(ENCODER_SPECS))

    def test_avx512_probe_is_cached_and_invalidates_on_ffmpeg_change(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "config.json"
            fake_ff = self._make_fake_bin(td, content=b"ffmpeg-v1")
            avx_probe_calls = 0

            def _fake_run_probe(cmd, timeout_sec, cancellation=None):
                nonlocal avx_probe_calls
                if "+avx512" in cmd:
                    avx_probe_calls += 1
                    return 0, "", 25.0, False
                return 0, "", 10.0, False

            with (
                patch("src.core.hardware.resolve_binary", return_value=str(fake_ff)),
                patch("src.core.hardware._cpu_reports_avx512", return_value=(True, "windows_api")),
                patch("src.core.hardware.detect_physical_gpu_vendors", return_value=({"amd"}, 1.0, "windows_setupapi")),
                patch("src.core.hardware._run_cancellable_probe", side_effect=_fake_run_probe),
                patch("src.core.hardware._probe_all_hw_scales", return_value=({}, 0)),
                patch("src.core.hardware._probe_all_av1_bframes", return_value=({}, 0)),
            ):
                # 首次实测：执行 1 次 AVX-512 子进程
                hw1 = detect_hardware(force=False, config_path=cfg)
                self.assertTrue(hw1["cpu_avx512"])
                self.assertEqual(avx_probe_calls, 1)

                # 二次缓存命中：0 次子进程（含骨架读取与 detect_hardware）
                skel, needs_probe, _ = get_hardware_cache_or_skeleton(config_path=cfg)
                self.assertFalse(needs_probe)
                self.assertTrue(skel["from_cache"])
                self.assertTrue(skel["cpu_avx512"])

                hw2 = detect_hardware(force=False, config_path=cfg)
                self.assertTrue(hw2["from_cache"])
                self.assertEqual(hw2["probe_timings"]["subprocess_count"], 0)
                self.assertEqual(avx_probe_calls, 1)

                # 修改 ffmpeg 文件内容（改变 size/mtime）：触发缓存失效并重测
                fake_ff.write_bytes(b"ffmpeg-v2-updated-binary")
                skel2, needs_probe2, _ = get_hardware_cache_or_skeleton(config_path=cfg)
                self.assertTrue(needs_probe2)
                self.assertTrue(skel2["probing"])

                hw3 = detect_hardware(force=False, config_path=cfg)
                self.assertFalse(hw3["from_cache"])
                self.assertEqual(avx_probe_calls, 2)

    def test_legacy_v110_cache_without_fingerprint_is_compatible(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "config.json"
            fake_ff = self._make_fake_bin(td)
            host = socket.gethostname()
            save_config(
                {
                    "hosts": {
                        host: {
                            "schema_version": CACHE_SCHEMA_VERSION,
                            "hostname": host,
                            "ffmpeg_path": str(fake_ff),
                            "available_encoders": ["libx265", "libx264"],
                            "recommended_encoder": "libx265",
                            "hw_scale": {},
                            "av1_bframes": {},
                            "details": [],
                            "probe_duration_sec": 1.2,
                        }
                    }
                },
                config_path=cfg,
            )
            with (
                patch("src.core.hardware.resolve_binary", return_value=str(fake_ff)),
                patch("src.core.hardware._cpu_reports_avx512", return_value=(False, "windows_api")),
            ):
                hw, needs_probe, _ = get_hardware_cache_or_skeleton(config_path=cfg)
            self.assertFalse(needs_probe)
            self.assertTrue(hw["from_cache"])
            self.assertEqual(hw["recommended_encoder"], "libx265")

    def test_probe_cancellation_stops_subprocess_and_does_not_write_cache(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "config.json"
            cancellation = ProbeCancellation()

            def _cancel_soon() -> None:
                time.sleep(0.15)
                cancellation.cancel()

            sleeper_cmd = [sys.executable, "-c", "import time; time.sleep(10)"]
            th = threading.Thread(target=_cancel_soon, daemon=True)
            th.start()

            from src.core.hardware import _run_cancellable_probe

            t0 = time.perf_counter()
            with self.assertRaises(ProbeCancelledError):
                _run_cancellable_probe(sleeper_cmd, timeout_sec=10.0, cancellation=cancellation)
            elapsed = time.perf_counter() - t0
            self.assertLess(elapsed, 2.0)
            self.assertFalse(cfg.exists())


class FFmpegVersionCacheTests(unittest.TestCase):
    def test_version_cache_hit_miss_and_invalidation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            backup_dir = bin_dir / "backup"
            bin_dir.mkdir(parents=True)
            ff = bin_dir / "ffmpeg.exe"
            fp = bin_dir / "ffprobe.exe"
            ff.write_bytes(b"ffmpeg-bin-1")
            fp.write_bytes(b"ffprobe-bin-1")
            cfg = root / "config.json"

            probe_calls: list[str] = []

            def _fake_probe(path, timeout_sec=6.0):
                name = Path(path).name.lower()
                probe_calls.append(str(path))
                if "backup" in str(path).lower():
                    return True, "8.0.1", "8.0.1-essentials", 42.0
                return True, "8.1.1", "8.1.1-essentials", 35.0 if name == "ffmpeg.exe" else 30.0

            def _fake_resolve(name: str) -> str:
                return str(ff if name == "ffmpeg" else fp)

            with (
                patch("src.core.updater.get_bin_dir", return_value=bin_dir),
                patch("src.core.updater.get_backup_dir", return_value=backup_dir),
                patch("src.core.updater.resolve_binary", side_effect=_fake_resolve),
                patch("src.core.updater._probe_binary_version_timed", side_effect=_fake_probe),
            ):
                # 1. allow_probe=False 缓存未命中：0 子进程，返回 probing=True
                skel = get_ffmpeg_info(use_cache=True, allow_probe=False, config_path=cfg)
                self.assertTrue(skel["probing"])
                self.assertEqual(skel["subprocess_count"], 0)
                self.assertEqual(len(probe_calls), 0)

                # 2. allow_probe=True 首次探测：探测 ffmpeg + ffprobe 各 1 次并写缓存
                info1 = get_ffmpeg_info(use_cache=True, allow_probe=True, config_path=cfg)
                self.assertFalse(info1["probing"])
                self.assertEqual(info1["version"], "8.1.1")
                self.assertEqual(info1["ffprobe_version"], "8.1.1")
                self.assertEqual(info1["subprocess_count"], 2)
                self.assertEqual(len(probe_calls), 2)

                # 3. 二次读取命中缓存：0 子进程
                info2 = get_ffmpeg_info(use_cache=True, allow_probe=True, config_path=cfg)
                self.assertTrue(info2["from_cache"])
                self.assertEqual(info2["subprocess_count"], 0)
                self.assertEqual(len(probe_calls), 2)

                # 4. 存在 backup 后首次探测 backup 1 次，再次读取命中缓存 0 子进程
                backup_dir.mkdir(parents=True)
                (backup_dir / "ffmpeg.exe").write_bytes(b"bk-ff-1")
                (backup_dir / "ffprobe.exe").write_bytes(b"bk-fp-1")
                info3 = get_ffmpeg_info(use_cache=True, allow_probe=True, config_path=cfg)
                self.assertTrue(info3["has_backup"])
                self.assertEqual(info3["backup_version"], "8.0.1")
                self.assertEqual(info3["subprocess_count"], 1)

                info4 = get_ffmpeg_info(use_cache=True, allow_probe=True, config_path=cfg)
                self.assertTrue(info4["from_cache"])
                self.assertEqual(info4["subprocess_count"], 0)

                # 5. 修改 ffmpeg.exe 文件内容：缓存失效，重新探测 ffmpeg
                ff.write_bytes(b"ffmpeg-bin-2-modified")
                info5 = get_ffmpeg_info(use_cache=True, allow_probe=True, config_path=cfg)
                self.assertFalse(info5["from_cache"])
                self.assertEqual(info5["subprocess_count"], 1)

                # 6. 显式失效缓存
                invalidate_ffmpeg_version_cache(config_path=cfg)
                info6 = get_ffmpeg_info(use_cache=True, allow_probe=False, config_path=cfg)
                self.assertTrue(info6["probing"])


class BridgeNonBlockingStartupTests(unittest.TestCase):
    def test_init_state_is_non_blocking_and_protects_queue_and_user_prefs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "config.json"
            probe_gate = threading.Event()
            done_event = threading.Event()
            emitted: list[tuple[str, dict]] = []

            fake_hw_result = {
                "schema_version": CACHE_SCHEMA_VERSION,
                "hostname": socket.gethostname(),
                "ffmpeg_path": "ffmpeg",
                "available_encoders": ["hevc_amf", "libx265", "libx264"],
                "recommended_encoder": "hevc_amf",
                "hw_scale": {},
                "av1_bframes": {},
                "cpu_avx512": False,
                "cpu_avx512_info": {"supported": False},
                "logical_cpus": [0, 1],
                "cpu_core_types": {},
                "affinity_supported": True,
                "affinity_note": "",
                "probe_duration_sec": 0.42,
                "probe_timings": {"total_ms": 420.0, "subprocess_count": 5},
                "detected_at": "2026-12-31T00:00:00+00:00",
                "details": [],
                "from_cache": False,
                "probing": False,
                "probe_error": "",
                "config_path": str(cfg),
            }

            fake_ff_result = {
                "available": True,
                "version": "9.1",
                "raw_version": "9.1",
                "ffmpeg_path": "ffmpeg",
                "ffprobe_available": True,
                "ffprobe_version": "9.1",
                "ffprobe_raw_version": "9.1",
                "ffprobe_path": "ffprobe",
                "is_bundled": False,
                "source": "system_path",
                "bin_dir": str(Path(td) / "bin"),
                "has_backup": False,
                "backup_version": "",
                "download_page_url": "https://www.gyan.dev/ffmpeg/builds/",
                "from_cache": False,
                "probing": False,
                "ffmpeg_probe_ms": 50.0,
                "ffprobe_probe_ms": 45.0,
                "last_ffmpeg_probe_ms": 50.0,
                "last_ffprobe_probe_ms": 45.0,
                "subprocess_count": 2,
            }

            def _slow_detect_hardware(force=False, cancellation=None, **kwargs):
                probe_gate.wait(timeout=3.0)
                update_config_section("hosts", lambda h: h.update({socket.gethostname(): fake_hw_result}), config_path=cfg)
                return dict(fake_hw_result)

            def _fake_get_ffmpeg_info(*, use_cache=True, allow_probe=True, config_path=None):
                if not allow_probe:
                    return {**fake_ff_result, "version": "检测中...", "probing": True, "subprocess_count": 0}
                return dict(fake_ff_result)

            bridge = AppBridge()

            def _capture_emit(event: str, payload: dict) -> None:
                emitted.append((event, payload))
                if event == "hardware_ready":
                    done_event.set()

            bridge._emit = _capture_emit  # type: ignore[method-assign]

            with (
                patch("src.core.config_store.get_config_path", return_value=cfg),
                patch("src.core.hardware.get_config_path", return_value=cfg),
                patch("src.api.bridge.get_hardware_cache_or_skeleton", return_value=({**fake_hw_result, "probing": True, "available_encoders": [], "recommended_encoder": "libx265"}, True, 1.0)),
                patch("src.api.bridge.detect_hardware", side_effect=_slow_detect_hardware),
                patch("src.api.bridge.get_ffmpeg_info", side_effect=_fake_get_ffmpeg_info),
            ):
                t0 = time.perf_counter()
                init = bridge.init_state()
                init_elapsed_ms = (time.perf_counter() - t0) * 1000

                # init_state 必须毫秒级非阻塞返回
                self.assertLess(init_elapsed_ms, 200.0)
                self.assertTrue(init["hardware"]["probing"])
                self.assertEqual(init["startup_metrics"]["init_subprocess_count"], 0)

                # D5=A：自检期间禁止开始压制、禁止重复触发硬件自检
                start_res = bridge.start_queue({"encoder": "libx265"})
                self.assertFalse(start_res["ok"])
                self.assertIn("硬件", start_res["error"])

                dup_res = bridge.redetect_hardware()
                self.assertTrue(dup_res.get("busy"))

                # 自检期间用户修改偏好（如切换深色主题）不得被后台硬件写入覆盖
                bridge.save_preferences({"theme": "dark", "target_value": 1.8})

                # 放行后台探测完成
                probe_gate.set()
                self.assertTrue(done_event.wait(timeout=3.0))

                # 确认推送了 ffmpeg_info_ready 与 hardware_ready
                event_names = [e for e, _ in emitted]
                self.assertIn("ffmpeg_info_ready", event_names)
                self.assertIn("hardware_ready", event_names)

                # 确认 config.json 同时保留了用户偏好与后台硬件探测结果
                saved = load_config(cfg)
                self.assertEqual(saved["preferences"]["theme"], "dark")
                self.assertEqual(saved["preferences"]["target_value"], 1.8)
                self.assertIn(socket.gethostname(), saved["hosts"])


if __name__ == "__main__":
    unittest.main()
