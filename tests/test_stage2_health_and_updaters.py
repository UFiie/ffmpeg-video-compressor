# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""第二阶段（诊断与完整性管理、单次 MotW 解除、更新回滚加固及主程序严格校验）单元测试。"""

from __future__ import annotations

import hashlib
import io
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import build as build_script
from src.api.bridge import AppBridge
from src.core.app_updater import AppUpdater, _APPLY_PS1_TEMPLATE
from src.core.ffmpeg_health import (
    check_motw_status,
    compute_file_sha256,
    diagnose_ffmpeg_startup,
    record_trusted_in_app_update,
    unblock_managed_ffmpeg,
    verify_managed_ffmpeg_integrity,
)
from src.core.updater import BACKUP_META_FILENAME, FFmpegUpdater


def _write_fake_motw(path: Path, zone_id: str = "3") -> bool:
    if os.name != "nt":
        return False
    try:
        with open(f"{path}:Zone.Identifier", "w", encoding="utf-8") as fh:
            fh.write(f"[ZoneTransfer]\nZoneId={zone_id}\nHostUrl=https://github.com/UFiie/ffmpeg-video-compressor\n")
        return True
    except OSError:
        return False


def _make_manifest(manifest_path: Path, ff_path: Path, fp_path: Path, version: str = "8.1.1") -> None:
    ff_sha, ff_size, _ = compute_file_sha256(ff_path)
    fp_sha, fp_size, _ = compute_file_sha256(fp_path)
    data = {
        "schema_version": 1,
        "app_version": "v1.11",
        "source": "official_portable",
        "files": {
            "ffmpeg.exe": {"filename": "ffmpeg.exe", "sha256": ff_sha, "size": ff_size, "version": version},
            "ffprobe.exe": {"filename": "ffprobe.exe", "sha256": fp_sha, "size": fp_size, "version": version},
        },
    }
    manifest_path.write_text(json.dumps(data, indent=2), encoding="utf-8")


class MotwAndIntegrityTests(unittest.TestCase):
    def test_verify_integrity_states_and_trusted_sources(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            manifest_path = root / "ffmpeg_manifest.json"
            trust_store = root / "trusted_records.json"

            ff = bin_dir / "ffmpeg.exe"
            fp = bin_dir / "ffprobe.exe"
            ff.write_bytes(b"official-ffmpeg-8.1.1")
            fp.write_bytes(b"official-ffprobe-8.1.1")

            # 1. 无清单且无更新记录 -> unknown
            res_unk = verify_managed_ffmpeg_integrity(
                bin_dir=bin_dir, manifest_path=manifest_path, store_path=trust_store
            )
            self.assertEqual(res_unk["overall"], "unknown")
            self.assertFalse(res_unk["all_verified"])

            # 2. 命中出厂只读清单 -> verified (official_portable)
            _make_manifest(manifest_path, ff, fp, version="8.1.1")
            res_ok = verify_managed_ffmpeg_integrity(
                bin_dir=bin_dir, manifest_path=manifest_path, store_path=trust_store
            )
            self.assertEqual(res_ok["overall"], "verified")
            self.assertEqual(res_ok["source"], "official_portable")
            self.assertTrue(res_ok["all_verified"])

            # 3. 替换为应用内更新版并写入 LocalAppData 受信任记录 -> verified (in_app_update)
            ff.write_bytes(b"updated-ffmpeg-8.2.0")
            fp.write_bytes(b"updated-ffprobe-8.2.0")
            ff_sha, ff_size, _ = compute_file_sha256(ff)
            fp_sha, fp_size, _ = compute_file_sha256(fp)
            record_trusted_in_app_update(
                bin_dir=bin_dir,
                ffmpeg_sha256=ff_sha,
                ffmpeg_size=ff_size,
                ffmpeg_version="8.2.0",
                ffprobe_sha256=fp_sha,
                ffprobe_size=fp_size,
                ffprobe_version="8.2.0",
                store_path=trust_store,
            )
            res_upd = verify_managed_ffmpeg_integrity(
                bin_dir=bin_dir, manifest_path=manifest_path, store_path=trust_store
            )
            self.assertEqual(res_upd["overall"], "verified")
            self.assertEqual(res_upd["source"], "in_app_update")

            # 4. 用户自定义不同版本 -> custom
            ff.write_bytes(b"custom-ffmpeg-9.9.9")
            fp.write_bytes(b"custom-ffprobe-9.9.9")
            res_custom = verify_managed_ffmpeg_integrity(
                bin_dir=bin_dir,
                manifest_path=manifest_path,
                store_path=trust_store,
                current_versions={"ffmpeg.exe": "9.9.9", "ffprobe.exe": "9.9.9"},
            )
            self.assertEqual(res_custom["overall"], "custom")
            self.assertFalse(res_custom["all_verified"])

            # 5. 同版本号但内容被篡改 -> mismatch
            res_mismatch = verify_managed_ffmpeg_integrity(
                bin_dir=bin_dir,
                manifest_path=manifest_path,
                store_path=trust_store,
                current_versions={"ffmpeg.exe": "8.2.0", "ffprobe.exe": "8.2.0"},
            )
            self.assertEqual(res_mismatch["overall"], "mismatch")

    def test_motw_detect_and_explicit_unblock_on_ntfs(self) -> None:
        if os.name != "nt":
            self.skipTest("仅在 Windows NTFS 上验证 ADS MotW")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            manifest_path = root / "ffmpeg_manifest.json"
            trust_store = root / "trusted.json"
            ff = bin_dir / "ffmpeg.exe"
            fp = bin_dir / "ffprobe.exe"
            ff.write_bytes(b"verified-ffmpeg")
            fp.write_bytes(b"verified-ffprobe")

            if not _write_fake_motw(ff) or not _write_fake_motw(fp):
                self.skipTest("当前临时目录不支持写入 NTFS Zone.Identifier")

            self.assertEqual(check_motw_status(ff)["status"], "present")
            self.assertEqual(check_motw_status(ff)["zone_id"], "3")

            # 无可信清单时：必须拒绝解除，保留原安全标记
            refused = unblock_managed_ffmpeg(
                bin_dir=bin_dir, manifest_path=manifest_path, store_path=trust_store
            )
            self.assertFalse(refused["ok"])
            self.assertEqual(refused["removed_count"], 0)
            self.assertEqual(check_motw_status(ff)["status"], "present")
            self.assertEqual(check_motw_status(fp)["status"], "present")

            # 提供匹配的出厂清单后：单次显式解除成功并复检 absent
            _make_manifest(manifest_path, ff, fp)
            ok_res = unblock_managed_ffmpeg(
                bin_dir=bin_dir, manifest_path=manifest_path, store_path=trust_store
            )
            self.assertTrue(ok_res["ok"])
            self.assertEqual(ok_res["removed_count"], 2)
            self.assertEqual(check_motw_status(ff)["status"], "absent")
            self.assertEqual(check_motw_status(fp)["status"], "absent")

    def test_motw_unsupported_and_denied_handling(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ff = Path(td) / "ffmpeg.exe"
            ff.write_bytes(b"bin")
            with patch("src.core.ffmpeg_health._volume_supports_named_streams", return_value=False):
                st = check_motw_status(ff)
            self.assertEqual(st["status"], "unsupported")

            with (
                patch("src.core.ffmpeg_health._volume_supports_named_streams", return_value=True),
                patch("builtins.open", side_effect=PermissionError("Access denied")),
            ):
                st2 = check_motw_status(ff)
            self.assertEqual(st2["status"], "denied")


class DiagnosticsTests(unittest.TestCase):
    def test_diagnose_classifies_abnormal_latency_and_identifies_edr_scanning(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bin_dir = Path(td) / "bin"
            bin_dir.mkdir()
            ff = bin_dir / "ffmpeg.exe"
            fp = bin_dir / "ffprobe.exe"
            ff.write_bytes(b"ff")
            fp.write_bytes(b"fp")

            with (
                patch("src.core.ffmpeg_health.resolve_binary", side_effect=lambda n: str(ff if n == "ffmpeg" else fp)),
                patch("src.core.ffmpeg_health.get_ffmpeg_info", return_value={"available": True, "version": "8.1.1", "ffprobe_available": True, "ffprobe_version": "8.1.1", "is_bundled": True, "source": "bundled"}),
                patch("src.core.ffmpeg_health._probe_binary_version_timed", return_value=(True, "8.1.1", "8.1.1", 3380.0)),
                patch("src.core.ffmpeg_health.get_managed_motw_summary", return_value={"overall": "present", "any_present": True, "files": {}}),
            ):
                report = diagnose_ffmpeg_startup(run_benchmark=True, previous_warm_ms=3400.0, bin_dir=bin_dir)

            self.assertEqual(report["perf_status"], "abnormal")
            self.assertEqual(report["delta_ms"], -20.0)
            combined_text = " ".join(report["findings"] + report["suggestions"])
            self.assertIn("终端防护", combined_text)
            self.assertIn("MotW", combined_text)


class FFmpegUpdaterAndRollbackHardeningTests(unittest.TestCase):
    def test_update_records_trusted_hash_and_rollback_rejects_tampering(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            backup_dir = bin_dir / "backup"
            bin_dir.mkdir(parents=True)
            cfg = root / "config.json"
            trust_store = root / "trusted.json"
            manifest_path = root / "missing_manifest.json"

            old_ff_bytes = b"old-ffmpeg-8.0.0"
            old_fp_bytes = b"old-ffprobe-8.0.0"
            (bin_dir / "ffmpeg.exe").write_bytes(old_ff_bytes)
            (bin_dir / "ffprobe.exe").write_bytes(old_fp_bytes)

            new_ff_bytes = b"new-ffmpeg-8.1.1"
            new_fp_bytes = b"new-ffprobe-8.1.1"
            zip_buf = io.BytesIO()
            with zipfile.ZipFile(zip_buf, "w") as zf:
                zf.writestr("ffmpeg-8.1.1-essentials/bin/ffmpeg.exe", new_ff_bytes)
                zf.writestr("ffmpeg-8.1.1-essentials/bin/ffprobe.exe", new_fp_bytes)
            zip_bytes = zip_buf.getvalue()
            zip_sha = hashlib.sha256(zip_bytes).hexdigest()

            class _FakeResp:
                def __init__(self, data: bytes) -> None:
                    self._bio = io.BytesIO(data)
                    self.headers = {"Content-Length": str(len(data))}

                def read(self, n: int = -1) -> bytes:
                    return self._bio.read(n)

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

            def _fake_probe_ver(path, timeout_sec=6.0):
                content = Path(path).read_bytes()
                if b"8.1.1" in content:
                    return True, "8.1.1", "8.1.1-essentials"
                return True, "8.0.0", "8.0.0-essentials"

            updater = FFmpegUpdater()
            with (
                patch("src.core.updater.get_bin_dir", return_value=bin_dir),
                patch("src.core.updater.get_backup_dir", return_value=backup_dir),
                patch("src.core.config_store.get_config_path", return_value=cfg),
                patch("src.core.ffmpeg_health.get_local_trust_store_path", return_value=trust_store),
                patch("src.core.updater._http_get_text", return_value=f"{zip_sha}  ffmpeg-release-essentials.zip"),
                patch("urllib.request.urlopen", return_value=_FakeResp(zip_bytes)),
                patch("src.core.updater._probe_binary_version", side_effect=_fake_probe_ver),
            ):
                upd_res = updater.update()

            self.assertTrue(upd_res["ok"], upd_res)
            self.assertEqual(upd_res["new_version"], "8.1.1")
            self.assertTrue((backup_dir / BACKUP_META_FILENAME).is_file())
            self.assertFalse(upd_res["motw_status"]["any_present"])

            # 新安装的文件应通过本机受信任更新记录校验
            integrity = verify_managed_ffmpeg_integrity(
                bin_dir=bin_dir, manifest_path=manifest_path, store_path=trust_store
            )
            self.assertEqual(integrity["overall"], "verified")
            self.assertEqual(integrity["source"], "in_app_update")

            # 篡改备份文件后：必须拒绝回滚，且 bin/ 中 8.1.1 不被破坏
            (backup_dir / "ffmpeg.exe").write_bytes(b"TAMPERED-BACKUP-8.0.0")
            with (
                patch("src.core.updater.get_bin_dir", return_value=bin_dir),
                patch("src.core.updater.get_backup_dir", return_value=backup_dir),
                patch("src.core.config_store.get_config_path", return_value=cfg),
                patch("src.core.updater._probe_binary_version", side_effect=_fake_probe_ver),
            ):
                rb_fail = updater.rollback()
            self.assertFalse(rb_fail["ok"])
            self.assertIn("SHA-256", rb_fail["error"])
            self.assertEqual((bin_dir / "ffmpeg.exe").read_bytes(), new_ff_bytes)

            # 恢复完整备份文件后：正常回滚成功并清理 backup/
            (backup_dir / "ffmpeg.exe").write_bytes(old_ff_bytes)
            with (
                patch("src.core.updater.get_bin_dir", return_value=bin_dir),
                patch("src.core.updater.get_backup_dir", return_value=backup_dir),
                patch("src.core.config_store.get_config_path", return_value=cfg),
                patch("src.core.updater._probe_binary_version", side_effect=_fake_probe_ver),
            ):
                rb_ok = updater.rollback()
            self.assertTrue(rb_ok["ok"], rb_ok)
            self.assertEqual(rb_ok["restored_version"], "8.0.0")
            self.assertEqual((bin_dir / "ffmpeg.exe").read_bytes(), old_ff_bytes)
            self.assertFalse(backup_dir.exists())


class AppUpdaterStrictSha256AndBuildTests(unittest.TestCase):
    def test_app_updater_aborts_when_sha256_missing_d3a(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app_dir = Path(td)
            updater = AppUpdater()
            release_without_sha = {
                "latest_version": "9.9.9",
                "latest_tag": "v9.9.9",
                "asset_name": "VideoCompressor-v9.9.9-win64-app.zip",
                "asset_url": "https://example.com/VideoCompressor-v9.9.9-win64-app.zip",
                "asset_size": 1024,
                "asset_sha256": "",
                "sha_sidecar_url": "",
                "is_lightweight": True,
            }
            with (
                patch("src.core.app_updater.is_frozen_app", return_value=True),
                patch("src.core.app_updater.get_app_dir", return_value=app_dir),
            ):
                res = updater.prepare_update(release_info=release_without_sha)

            self.assertFalse(res["ok"])
            self.assertIn("SHA-256", res["error"])
            self.assertFalse((app_dir / "_update_staging").exists())

    def test_apply_script_preserves_manifest_when_bin_kept(self) -> None:
        self.assertIn("ffmpeg_manifest.json", _APPLY_PS1_TEMPLATE)
        self.assertIn("if (-not $binReplaced)", _APPLY_PS1_TEMPLATE)

    def test_build_helpers_generate_manifest_and_zip_sha256_sidecars(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            app_dir = root / "VideoCompressor"
            (app_dir / "bin").mkdir(parents=True)
            (app_dir / "_internal").mkdir(parents=True)
            (app_dir / "VideoCompressor.exe").write_bytes(b"exe-content")
            (app_dir / "_internal" / "runtime.dll").write_bytes(b"dll-content")
            (app_dir / "bin" / "ffmpeg.exe").write_bytes(b"ff-bin")
            (app_dir / "bin" / "ffprobe.exe").write_bytes(b"fp-bin")

            with patch.object(build_script, "_probe_version_short", return_value="8.1.1"):
                manifest_path = build_script._write_ffmpeg_manifest(app_dir, "v1.11")
            self.assertIsNotNone(manifest_path)
            assert manifest_path is not None
            self.assertTrue(manifest_path.is_file())

            # 验证生成的清单可直接通过 ffmpeg_health 校验
            check = verify_managed_ffmpeg_integrity(
                bin_dir=app_dir / "bin",
                manifest_path=manifest_path,
                store_path=root / "empty_store.json",
            )
            self.assertTrue(check["all_verified"])

            # 完整便携包包含 bin/、manifest 与 .sha256 伴随文件
            full_zip = root / "VideoCompressor-v1.11-win64-portable.zip"
            build_script._create_portable_zip(app_dir, full_zip, exclude_bin=False)
            full_sha_file = root / "VideoCompressor-v1.11-win64-portable.zip.sha256"
            self.assertTrue(full_sha_file.is_file())
            self.assertTrue(full_sha_file.read_text(encoding="utf-8").startswith(build_script._compute_file_sha256(full_zip)))
            with zipfile.ZipFile(full_zip, "r") as zf:
                names = set(zf.namelist())
                self.assertIn("VideoCompressor/bin/ffmpeg.exe", names)
                self.assertIn("VideoCompressor/_internal/ffmpeg_manifest.json", names)

            # 轻量包不含 bin/ 与 ffmpeg_manifest.json，但生成 .sha256 伴随文件
            app_zip = root / "VideoCompressor-v1.11-win64-app.zip"
            build_script._create_portable_zip(app_dir, app_zip, exclude_bin=True)
            app_sha_file = root / "VideoCompressor-v1.11-win64-app.zip.sha256"
            self.assertTrue(app_sha_file.is_file())
            self.assertTrue(app_sha_file.read_text(encoding="utf-8").startswith(build_script._compute_file_sha256(app_zip)))
            with zipfile.ZipFile(app_zip, "r") as zf:
                names = set(zf.namelist())
                self.assertNotIn("VideoCompressor/bin/ffmpeg.exe", names)
                self.assertNotIn("VideoCompressor/_internal/ffmpeg_manifest.json", names)


class BridgeStage2MutexTests(unittest.TestCase):
    def test_bridge_blocks_unblock_and_diagnose_during_probing_or_queue(self) -> None:
        bridge = AppBridge()
        bridge._hardware_probing = True
        self.assertFalse(bridge.diagnose_ffmpeg_startup()["ok"])
        self.assertFalse(bridge.unblock_ffmpeg_motw()["ok"])

        bridge._hardware_probing = False
        bridge._queue_running = True
        self.assertFalse(bridge.unblock_ffmpeg_motw()["ok"])


if __name__ == "__main__":
    unittest.main()
