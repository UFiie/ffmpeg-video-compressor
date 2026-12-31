# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""FFmpeg/FFprobe 按需 SHA-256 完整性校验、MotW 状态检测/单次安全解除与启动耗时诊断模块。"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import get_project_root, resolve_binary
from .updater import _probe_binary_version_timed, get_bin_dir, get_ffmpeg_info

MANIFEST_FILENAME = "ffmpeg_manifest.json"
MANIFEST_SCHEMA_VERSION = 1
TRUSTED_RECORDS_SCHEMA_VERSION = 1

# 启动耗时诊断参考阈值（ms）
LATENCY_NORMAL_MAX_MS = 500.0
LATENCY_SLOW_MAX_MS = 1500.0

# Windows NTFS GetVolumeInformationW 命名数据流能力标志
_FILE_NAMED_STREAMS = 0x00040000
_HASH_CHUNK_SIZE = 1024 * 1024  # 1 MiB 流式分块

_TRUSTED_LOCK = threading.RLock()


def get_managed_binary_paths() -> dict[str, Path]:
    """仅返回应用管理的 bin/ffmpeg.exe 与 bin/ffprobe.exe 路径，绝不扩大范围。"""
    bin_dir = get_bin_dir()
    return {
        "ffmpeg": bin_dir / "ffmpeg.exe",
        "ffprobe": bin_dir / "ffprobe.exe",
    }


def get_manifest_path() -> Path:
    """定位随发布包内置的只读 FFmpeg 出厂校验清单（位于 _internal/ffmpeg_manifest.json）。"""
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidate = Path(meipass) / MANIFEST_FILENAME
            if candidate.is_file():
                return candidate
        return get_project_root() / "_internal" / MANIFEST_FILENAME
    return get_project_root() / "src" / "core" / MANIFEST_FILENAME


def get_local_trust_store_path() -> Path:
    """返回本机当前 Windows 用户隔离目录（%LOCALAPPDATA%\\VideoCompressor\\trusted_ffmpeg_records.json）。"""
    if os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            return Path(local_app_data) / "VideoCompressor" / "trusted_ffmpeg_records.json"
    return Path.home() / ".local" / "share" / "VideoCompressor" / "trusted_ffmpeg_records.json"


def compute_file_sha256(path: Path) -> tuple[str, int, float]:
    """流式计算单个文件的 SHA-256，返回 (小写64位十六进制, 文件字节数, 耗时ms)。"""
    t0 = time.perf_counter()
    hasher = hashlib.sha256()
    total_size = 0
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(_HASH_CHUNK_SIZE)
            if not chunk:
                break
            hasher.update(chunk)
            total_size += len(chunk)
    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    return hasher.hexdigest().lower(), total_size, elapsed_ms


def _norm_path_key(path: Path) -> str:
    try:
        return os.path.normcase(str(path.resolve()))
    except OSError:
        return os.path.normcase(str(path))


def load_bundled_manifest(manifest_path: Path | None = None) -> dict[str, Any] | None:
    """读取随发布包内置的出厂 FFmpeg 校验清单；不存在或格式损坏时返回 None。"""
    path = manifest_path if manifest_path is not None else get_manifest_path()
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict) or not isinstance(data.get("files"), dict):
            return None
        return data
    except (OSError, json.JSONDecodeError, UnicodeError):
        return None


def _load_trusted_records(store_path: Path | None = None) -> dict[str, Any]:
    path = store_path if store_path is not None else get_local_trust_store_path()
    with _TRUSTED_LOCK:
        if not path.is_file():
            return {"schema_version": TRUSTED_RECORDS_SCHEMA_VERSION, "installations": {}}
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict) and isinstance(data.get("installations"), dict):
                return data
        except (OSError, json.JSONDecodeError, UnicodeError):
            pass
        return {"schema_version": TRUSTED_RECORDS_SCHEMA_VERSION, "installations": {}}


def _save_trusted_records(data: dict[str, Any], store_path: Path | None = None) -> None:
    path = store_path if store_path is not None else get_local_trust_store_path()
    with _TRUSTED_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, path)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass


def record_trusted_in_app_update(
    *,
    bin_dir: Path | None = None,
    ffmpeg_sha256: str,
    ffmpeg_size: int,
    ffmpeg_version: str,
    ffprobe_sha256: str,
    ffprobe_size: int,
    ffprobe_version: str = "",
    zip_sha256: str = "",
    source: str = "in_app_update",
    store_path: Path | None = None,
) -> None:
    """在应用内受信任更新（已校验官方 zip SHA-256）完成后，将两个 EXE 的哈希写入本机当前用户隔离记录。"""
    target_bin = bin_dir if bin_dir is not None else get_bin_dir()
    key = _norm_path_key(target_bin)
    now_iso = datetime.now(timezone.utc).isoformat()

    with _TRUSTED_LOCK:
        data = _load_trusted_records(store_path=store_path)
        installs = data.setdefault("installations", {})
        entry = installs.get(key)
        if not isinstance(entry, dict):
            entry = {"history": []}
            installs[key] = entry

        record = {
            "source": source,
            "zip_sha256": zip_sha256.lower(),
            "recorded_at": now_iso,
            "files": {
                "ffmpeg.exe": {
                    "filename": "ffmpeg.exe",
                    "sha256": ffmpeg_sha256.lower(),
                    "size": int(ffmpeg_size),
                    "version": ffmpeg_version,
                },
                "ffprobe.exe": {
                    "filename": "ffprobe.exe",
                    "sha256": ffprobe_sha256.lower(),
                    "size": int(ffprobe_size),
                    "version": ffprobe_version or ffmpeg_version,
                },
            },
        }
        entry["current"] = record
        history = entry.get("history")
        if not isinstance(history, list):
            history = []
        # 保留最近 5 条受信任记录（便于回滚后仍能识别历史应用内更新版本）
        history = [
            h for h in history
            if not (
                isinstance(h, dict)
                and (h.get("files") or {}).get("ffmpeg.exe", {}).get("sha256") == ffmpeg_sha256.lower()
                and (h.get("files") or {}).get("ffprobe.exe", {}).get("sha256") == ffprobe_sha256.lower()
            )
        ]
        history.insert(0, record)
        entry["history"] = history[:5]
        data["schema_version"] = TRUSTED_RECORDS_SCHEMA_VERSION
        _save_trusted_records(data, store_path=store_path)


def _find_trusted_entry_for_file(
    filename: str,
    actual_sha256: str,
    *,
    bin_dir: Path,
    manifest: dict[str, Any] | None,
    trusted_records: dict[str, Any],
) -> tuple[bool, str, dict[str, Any] | None]:
    """按优先级核对文件哈希是否命中可信标准值：1) 出厂只读清单；2) 本机用户受信任更新记录。"""
    sha_lower = actual_sha256.lower()
    if manifest and isinstance(manifest.get("files"), dict):
        m_item = manifest["files"].get(filename)
        if isinstance(m_item, dict) and str(m_item.get("sha256") or "").lower() == sha_lower:
            return True, str(manifest.get("source") or "official_portable"), m_item

    key = _norm_path_key(bin_dir)
    install = (trusted_records.get("installations") or {}).get(key)
    if isinstance(install, dict):
        candidates: list[dict[str, Any]] = []
        if isinstance(install.get("current"), dict):
            candidates.append(install["current"])
        if isinstance(install.get("history"), list):
            candidates.extend(h for h in install["history"] if isinstance(h, dict))
        for rec in candidates:
            r_item = (rec.get("files") or {}).get(filename)
            if isinstance(r_item, dict) and str(r_item.get("sha256") or "").lower() == sha_lower:
                return True, str(rec.get("source") or "in_app_update"), r_item

    return False, "", None


def is_pair_in_trusted_sources(
    ffmpeg_sha256: str,
    ffprobe_sha256: str,
    *,
    bin_dir: Path | None = None,
    manifest_path: Path | None = None,
    store_path: Path | None = None,
) -> bool:
    """判断一对 ffmpeg.exe / ffprobe.exe 哈希是否均命中出厂只读清单或本机用户受信任更新记录。"""
    target_bin = bin_dir if bin_dir is not None else get_bin_dir()
    manifest = load_bundled_manifest(manifest_path=manifest_path)
    trusted_records = _load_trusted_records(store_path=store_path)
    ff_ok, _, _ = _find_trusted_entry_for_file(
        "ffmpeg.exe",
        ffmpeg_sha256,
        bin_dir=target_bin,
        manifest=manifest,
        trusted_records=trusted_records,
    )
    fp_ok, _, _ = _find_trusted_entry_for_file(
        "ffprobe.exe",
        ffprobe_sha256,
        bin_dir=target_bin,
        manifest=manifest,
        trusted_records=trusted_records,
    )
    return ff_ok and fp_ok


def _has_any_expected_reference(
    filename: str,
    *,
    bin_dir: Path,
    manifest: dict[str, Any] | None,
    trusted_records: dict[str, Any],
) -> tuple[bool, str]:
    """判断当前安装目录是否存在该文件的可信标准参考值，并返回期望版本号（若有）。"""
    key = _norm_path_key(bin_dir)
    install = (trusted_records.get("installations") or {}).get(key)
    if isinstance(install, dict) and isinstance(install.get("current"), dict):
        cur_item = (install["current"].get("files") or {}).get(filename)
        if isinstance(cur_item, dict) and cur_item.get("sha256"):
            return True, str(cur_item.get("version") or "")
    if manifest and isinstance(manifest.get("files"), dict):
        m_item = manifest["files"].get(filename)
        if isinstance(m_item, dict) and m_item.get("sha256"):
            return True, str(m_item.get("version") or "")
    return False, ""


def _volume_supports_named_streams(path: Path) -> bool | None:
    """检查目标文件所在卷是否支持 NTFS 命名数据流（ADS）。无法判断时返回 None。"""
    if os.name != "nt":
        return False
    try:
        from ctypes import wintypes

        resolved = path.resolve()
        drive = resolved.drive
        if not drive:
            return None
        root_path = f"{drive}\\"
        fs_flags = wintypes.DWORD(0)
        fs_name_buf = ctypes.create_unicode_buffer(64)
        get_vol = ctypes.windll.kernel32.GetVolumeInformationW
        get_vol.argtypes = [
            wintypes.LPCWSTR,
            wintypes.LPWSTR,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(wintypes.DWORD),
            wintypes.LPWSTR,
            wintypes.DWORD,
        ]
        get_vol.restype = wintypes.BOOL
        ok = get_vol(
            root_path,
            None,
            0,
            None,
            None,
            ctypes.byref(fs_flags),
            fs_name_buf,
            len(fs_name_buf),
        )
        if not ok:
            return None
        return bool(fs_flags.value & _FILE_NAMED_STREAMS)
    except Exception:
        return None


def _parse_zone_identifier(text: str) -> dict[str, str]:
    info: dict[str, str] = {}
    for line in text.splitlines():
        m = re.match(r"^\s*([A-Za-z0-9_]+)\s*=\s*(.+?)\s*$", line)
        if m:
            info[m.group(1)] = m.group(2)
    return info


def check_motw_status(file_path: Path) -> dict[str, Any]:
    """检测单个应用管理文件的 Windows MotW (Zone.Identifier) 状态。"""
    if not file_path.is_file():
        return {
            "path": str(file_path),
            "status": "unknown",
            "exists": False,
            "zone_id": "",
            "host_url": "",
            "error": "文件不存在",
        }

    if os.name != "nt":
        return {
            "path": str(file_path),
            "status": "unsupported",
            "exists": True,
            "zone_id": "",
            "host_url": "",
            "error": "当前操作系统不支持 Windows MotW",
        }

    supports_ads = _volume_supports_named_streams(file_path)
    if supports_ads is False:
        return {
            "path": str(file_path),
            "status": "unsupported",
            "exists": True,
            "zone_id": "",
            "host_url": "",
            "error": "当前文件系统不支持 NTFS 备用数据流（如 FAT32/exFAT）",
        }

    stream_path = f"{file_path}:Zone.Identifier"
    try:
        with open(stream_path, "r", encoding="utf-8", errors="replace") as fh:
            content = fh.read(4096)
        parsed = _parse_zone_identifier(content)
        return {
            "path": str(file_path),
            "status": "present",
            "exists": True,
            "zone_id": parsed.get("ZoneId", ""),
            "host_url": parsed.get("HostUrl", ""),
            "error": "",
        }
    except FileNotFoundError:
        return {
            "path": str(file_path),
            "status": "absent",
            "exists": True,
            "zone_id": "",
            "host_url": "",
            "error": "",
        }
    except PermissionError as exc:
        return {
            "path": str(file_path),
            "status": "denied",
            "exists": True,
            "zone_id": "",
            "host_url": "",
            "error": f"无权限读取安全标记: {exc}",
        }
    except OSError as exc:
        # 部分非 NTFS 卷在打开 ADS 时返回 ERROR_INVALID_NAME(123) 或 ERROR_NOT_SUPPORTED(50)
        winerr = getattr(exc, "winerror", None)
        if winerr in (50, 123, 161):
            return {
                "path": str(file_path),
                "status": "unsupported",
                "exists": True,
                "zone_id": "",
                "host_url": "",
                "error": f"文件系统不支持读取 MotW ({exc})",
            }
        return {
            "path": str(file_path),
            "status": "error",
            "exists": True,
            "zone_id": "",
            "host_url": "",
            "error": str(exc),
        }


def get_managed_motw_summary(bin_dir: Path | None = None) -> dict[str, Any]:
    """汇总 bin/ffmpeg.exe 与 bin/ffprobe.exe 的 MotW 状态（仅检查应用管理的两个文件）。"""
    target_bin = bin_dir if bin_dir is not None else get_bin_dir()
    files = {
        "ffmpeg.exe": check_motw_status(target_bin / "ffmpeg.exe"),
        "ffprobe.exe": check_motw_status(target_bin / "ffprobe.exe"),
    }
    statuses = [v["status"] for v in files.values()]
    if any(s == "present" for s in statuses):
        overall = "present"
    elif all(s == "absent" for s in statuses):
        overall = "absent"
    elif any(s == "unsupported" for s in statuses):
        overall = "unsupported"
    elif any(s == "denied" for s in statuses):
        overall = "denied"
    elif any(s == "error" for s in statuses):
        overall = "error"
    else:
        overall = "unknown"

    return {
        "overall": overall,
        "any_present": any(s == "present" for s in statuses),
        "files": files,
    }


def verify_managed_ffmpeg_integrity(
    *,
    bin_dir: Path | None = None,
    manifest_path: Path | None = None,
    store_path: Path | None = None,
    current_versions: dict[str, str] | None = None,
) -> dict[str, Any]:
    """对 bin/ffmpeg.exe 与 bin/ffprobe.exe 执行独立按需 SHA-256 完整性校验。"""
    target_bin = bin_dir if bin_dir is not None else get_bin_dir()
    manifest = load_bundled_manifest(manifest_path=manifest_path)
    trusted_records = _load_trusted_records(store_path=store_path)

    file_results: dict[str, dict[str, Any]] = {}
    total_hash_ms = 0.0

    for fname in ("ffmpeg.exe", "ffprobe.exe"):
        fpath = target_bin / fname
        if not fpath.is_file():
            file_results[fname] = {
                "filename": fname,
                "path": str(fpath),
                "status": "missing",
                "source": "missing",
                "sha256": "",
                "size": 0,
                "elapsed_ms": 0.0,
                "message": "应用 bin/ 目录中未找到该文件",
            }
            continue

        try:
            st_before = fpath.stat()
            actual_sha, size_bytes, elapsed_ms = compute_file_sha256(fpath)
            total_hash_ms += elapsed_ms
        except OSError as exc:
            file_results[fname] = {
                "filename": fname,
                "path": str(fpath),
                "status": "error",
                "source": "unknown",
                "sha256": "",
                "size": 0,
                "elapsed_ms": 0.0,
                "message": f"读取文件计算哈希失败: {exc}",
            }
            continue

        matched, matched_source, matched_item = _find_trusted_entry_for_file(
            fname,
            actual_sha,
            bin_dir=target_bin,
            manifest=manifest,
            trusted_records=trusted_records,
        )
        if matched:
            file_results[fname] = {
                "filename": fname,
                "path": str(fpath),
                "status": "verified",
                "source": matched_source,
                "sha256": actual_sha,
                "size": size_bytes,
                "mtime_ns": int(st_before.st_mtime_ns),
                "expected_version": str((matched_item or {}).get("version") or ""),
                "elapsed_ms": elapsed_ms,
                "message": "SHA-256 与可信标准值一致",
            }
            continue

        has_ref, expected_ver = _has_any_expected_reference(
            fname,
            bin_dir=target_bin,
            manifest=manifest,
            trusted_records=trusted_records,
        )
        if not has_ref:
            file_results[fname] = {
                "filename": fname,
                "path": str(fpath),
                "status": "unknown",
                "source": "unknown",
                "sha256": actual_sha,
                "size": size_bytes,
                "mtime_ns": int(st_before.st_mtime_ns),
                "elapsed_ms": elapsed_ms,
                "message": "缺少可信标准校验值（如源码运行或旧版便携包未内置清单）",
            }
            continue

        # 存在参考值但不匹配：若版本号明确不同于预期，标记为 custom（用户自定义版本），否则标记 mismatch
        cur_ver = (current_versions or {}).get(fname, "")
        if cur_ver and expected_ver and cur_ver != expected_ver:
            file_results[fname] = {
                "filename": fname,
                "path": str(fpath),
                "status": "custom",
                "source": "custom",
                "sha256": actual_sha,
                "size": size_bytes,
                "mtime_ns": int(st_before.st_mtime_ns),
                "expected_version": expected_ver,
                "elapsed_ms": elapsed_ms,
                "message": f"检测到用户自定义版本（当前 {cur_ver}，参考记录为 {expected_ver}）",
            }
        else:
            file_results[fname] = {
                "filename": fname,
                "path": str(fpath),
                "status": "mismatch",
                "source": "unknown",
                "sha256": actual_sha,
                "size": size_bytes,
                "mtime_ns": int(st_before.st_mtime_ns),
                "expected_version": expected_ver,
                "elapsed_ms": elapsed_ms,
                "message": "文件 SHA-256 与可信标准值不匹配（可能被自定义替换或已损坏）",
            }

    statuses = [r["status"] for r in file_results.values()]
    if all(s == "verified" for s in statuses):
        overall = "verified"
    elif any(s == "mismatch" for s in statuses):
        overall = "mismatch"
    elif any(s == "error" for s in statuses):
        overall = "error"
    elif any(s == "custom" for s in statuses):
        overall = "custom"
    elif all(s == "missing" for s in statuses):
        overall = "missing"
    elif any(s == "missing" for s in statuses):
        overall = "mismatch"
    else:
        overall = "unknown"

    sources = {r.get("source") for r in file_results.values() if r.get("source")}
    if overall == "verified":
        if "in_app_update" in sources and "official_portable" not in sources:
            overall_source = "in_app_update"
        elif "official_portable" in sources and "in_app_update" not in sources:
            overall_source = "official_portable"
        else:
            overall_source = "verified_mixed"
    elif overall == "custom":
        overall_source = "custom"
    elif overall == "missing":
        overall_source = "missing"
    else:
        overall_source = "unknown"

    return {
        "overall": overall,
        "source": overall_source,
        "all_verified": overall == "verified",
        "total_hash_ms": round(total_hash_ms, 1),
        "verified_at": datetime.now(timezone.utc).isoformat(),
        "has_bundled_manifest": manifest is not None,
        "files": file_results,
    }


def unblock_managed_ffmpeg(
    *,
    bin_dir: Path | None = None,
    manifest_path: Path | None = None,
    store_path: Path | None = None,
) -> dict[str, Any]:
    """用户显式触发的单次安全解除 MotW：仅针对通过实时 SHA-256 校验的 bin/ffmpeg.exe 与 bin/ffprobe.exe。"""
    target_bin = bin_dir if bin_dir is not None else get_bin_dir()
    motw_before = get_managed_motw_summary(bin_dir=target_bin)
    integrity = verify_managed_ffmpeg_integrity(
        bin_dir=target_bin,
        manifest_path=manifest_path,
        store_path=store_path,
    )

    per_file_actions: dict[str, dict[str, Any]] = {}
    removed_count = 0
    errors: list[str] = []

    for fname in ("ffmpeg.exe", "ffprobe.exe"):
        fpath = target_bin / fname
        m_before = motw_before["files"][fname]
        i_res = integrity["files"][fname]

        if m_before["status"] != "present":
            per_file_actions[fname] = {
                "action": "skipped",
                "reason": "未检测到 MotW 标记" if m_before["status"] == "absent" else (m_before.get("error") or m_before["status"]),
                "before": m_before["status"],
                "after": m_before["status"],
            }
            continue

        if i_res["status"] != "verified":
            reason = f"未通过可信 SHA-256 校验（状态：{i_res['status']}），已保留原有安全标记"
            errors.append(f"{fname}: {reason}")
            per_file_actions[fname] = {
                "action": "refused",
                "reason": reason,
                "before": "present",
                "after": "present",
            }
            continue

        # TOCTOU 防护：移除前再次核对文件大小与修改时间未发生变化
        try:
            st_now = fpath.stat()
            if int(st_now.st_size) != int(i_res["size"]) or int(st_now.st_mtime_ns) != int(i_res["mtime_ns"]):
                reason = "校验与操作期间文件发生变化，已中止解除并保留原安全状态"
                errors.append(f"{fname}: {reason}")
                per_file_actions[fname] = {
                    "action": "refused",
                    "reason": reason,
                    "before": "present",
                    "after": check_motw_status(fpath)["status"],
                }
                continue
        except OSError as exc:
            reason = f"无法复核文件状态: {exc}"
            errors.append(f"{fname}: {reason}")
            per_file_actions[fname] = {
                "action": "error",
                "reason": reason,
                "before": "present",
                "after": check_motw_status(fpath)["status"],
            }
            continue

        stream_path = f"{fpath}:Zone.Identifier"
        try:
            os.remove(stream_path)
        except FileNotFoundError:
            pass
        except PermissionError as exc:
            reason = f"权限不足或受系统安全策略限制，无法移除标记: {exc}"
            errors.append(f"{fname}: {reason}")
            per_file_actions[fname] = {
                "action": "error",
                "reason": reason,
                "before": "present",
                "after": check_motw_status(fpath)["status"],
            }
            continue
        except OSError as exc:
            reason = f"移除标记失败（文件可能被占用或目录只读）: {exc}"
            errors.append(f"{fname}: {reason}")
            per_file_actions[fname] = {
                "action": "error",
                "reason": reason,
                "before": "present",
                "after": check_motw_status(fpath)["status"],
            }
            continue

        # 操作后立即实测真实状态，绝不伪报成功
        m_after = check_motw_status(fpath)
        if m_after["status"] == "absent":
            removed_count += 1
            per_file_actions[fname] = {
                "action": "removed",
                "reason": "已解除互联网来源标记",
                "before": "present",
                "after": "absent",
            }
        else:
            reason = f"操作后复检标记仍为 {m_after['status']}"
            errors.append(f"{fname}: {reason}")
            per_file_actions[fname] = {
                "action": "error",
                "reason": reason,
                "before": "present",
                "after": m_after["status"],
            }

    motw_after = get_managed_motw_summary(bin_dir=target_bin)
    ok = (not errors) and (not motw_after["any_present"])
    return {
        "ok": ok,
        "removed_count": removed_count,
        "errors": errors,
        "motw_before": motw_before,
        "motw_after": motw_after,
        "integrity": integrity,
        "actions": per_file_actions,
    }


def _classify_latency(ms: float | None, ok: bool) -> str:
    if not ok or ms is None:
        return "error"
    if ms <= LATENCY_NORMAL_MAX_MS:
        return "normal"
    if ms <= LATENCY_SLOW_MAX_MS:
        return "slow"
    return "abnormal"


def diagnose_ffmpeg_startup(
    *,
    run_benchmark: bool = True,
    verify_integrity: bool = False,
    previous_warm_ms: float | None = None,
    bin_dir: Path | None = None,
    manifest_path: Path | None = None,
    store_path: Path | None = None,
) -> dict[str, Any]:
    """执行 FFmpeg/FFprobe 启动耗时诊断（区分冷/热启动）、MotW 检测、可选完整性校验与根因建议。"""
    target_bin = bin_dir if bin_dir is not None else get_bin_dir()
    info = get_ffmpeg_info(use_cache=True, allow_probe=not run_benchmark)
    motw = get_managed_motw_summary(bin_dir=target_bin)

    try:
        ffmpeg_path = resolve_binary("ffmpeg")
    except FileNotFoundError:
        ffmpeg_path = ""
    try:
        ffprobe_path = resolve_binary("ffprobe")
    except FileNotFoundError:
        ffprobe_path = ""

    ff_first_ms: float | None = None
    ff_warm_ms: float | None = None
    ff_ok = bool(info.get("available"))
    ff_ver = str(info.get("version") or "未知")
    fp_ms: float | None = None
    fp_ok = bool(info.get("ffprobe_available"))
    fp_ver = str(info.get("ffprobe_version") or "未知")

    if run_benchmark:
        if ffmpeg_path:
            ok1, ver1, _, ms1 = _probe_binary_version_timed(ffmpeg_path, timeout_sec=12.0)
            ff_first_ms = ms1
            ff_ok = ok1
            if ver1:
                ff_ver = ver1
            if ok1:
                # 第二次实测热启动，避免单次磁盘冷加载造成误报
                ok2, _, _, ms2 = _probe_binary_version_timed(ffmpeg_path, timeout_sec=12.0)
                ff_warm_ms = ms2 if ok2 else ms1
            else:
                ff_warm_ms = ms1
        if ffprobe_path:
            ok_p, ver_p, _, ms_p = _probe_binary_version_timed(ffprobe_path, timeout_sec=12.0)
            fp_ok = ok_p
            fp_ms = ms_p
            if ver_p:
                fp_ver = ver_p
    else:
        cached_ff_ms = float(info.get("last_ffmpeg_probe_ms") or info.get("ffmpeg_probe_ms") or 0.0)
        cached_fp_ms = float(info.get("last_ffprobe_probe_ms") or info.get("ffprobe_probe_ms") or 0.0)
        ff_warm_ms = cached_ff_ms if cached_ff_ms > 0 else None
        ff_first_ms = ff_warm_ms
        fp_ms = cached_fp_ms if cached_fp_ms > 0 else None

    integrity: dict[str, Any] | None = None
    if verify_integrity:
        integrity = verify_managed_ffmpeg_integrity(
            bin_dir=target_bin,
            manifest_path=manifest_path,
            store_path=store_path,
            current_versions={"ffmpeg.exe": ff_ver, "ffprobe.exe": fp_ver},
        )

    effective_ms = ff_warm_ms if ff_warm_ms is not None else ff_first_ms
    perf_status = _classify_latency(effective_ms, ff_ok)
    delta_ms: float | None = None
    if previous_warm_ms is not None and effective_ms is not None:
        delta_ms = round(effective_ms - previous_warm_ms, 1)

    # 结合 Issue #7 实测根因生成准确、不误导的诊断建议
    findings: list[str] = []
    suggestions: list[str] = []

    if not ffmpeg_path or not ff_ok:
        findings.append("未检测到可正常执行的 FFmpeg，无法完成压制。")
        suggestions.append("请使用「检查更新」自动安装官方 FFmpeg，或将 ffmpeg.exe / ffprobe.exe 放入程序 bin/ 目录。")
    elif perf_status == "abnormal":
        findings.append(
            f"FFmpeg 热启动耗时 {effective_ms:.0f} ms（>1500 ms），明显偏慢，会拖慢硬件自检、视频导入与压制启动。"
        )
        findings.append(
            "常见主因是安全软件 / 企业终端防护（如天擎等主动防御）对当前目录下未签名 EXE 执行每次实时扫描。"
        )
        suggestions.append(
            "优先建议将便携包整体移至本机受信任目录，或由您/管理员将应用目录加入终端防护信任白名单后重新诊断。"
        )
        if motw["any_present"]:
            findings.append("同时检测到 bin/ 下的可执行文件带有 Windows 互联网下载标记（MotW）。")
            suggestions.append(
                "可在下方通过 SHA-256 校验后点击「解除下载标记」消除 MotW 影响（注：若主因为安全软件目录扫描，仅解除 MotW 可能无法显著提速）。"
            )
    elif perf_status == "slow":
        findings.append(
            f"FFmpeg 启动耗时 {effective_ms:.0f} ms（500–1500 ms），略高于常规 SSD 热启动水平。"
        )
        suggestions.append("若便携包位于机械硬盘、U 盘或受监控的下载目录，建议移至本地 SSD 常规工作目录。")
        if motw["any_present"]:
            suggestions.append("如需进一步排查，可先校验 SHA-256 后按需解除 Windows 下载标记。")
    else:
        ms_txt = f"{effective_ms:.0f} ms" if effective_ms is not None else "正常"
        findings.append(f"FFmpeg 启动响应正常（{ms_txt}），未发现明显的启动性能瓶颈。")
        if motw["any_present"]:
            findings.append("检测到文件携带 Windows 下载标记（MotW），但当前启动耗时正常，不会显著影响体验。")
            suggestions.append("可保持现状，无需为性能刻意解除安全标记。")

    can_unblock = bool(
        info.get("is_bundled")
        and motw["any_present"]
        and (integrity is None or integrity.get("all_verified"))
    )

    return {
        "ok": ff_ok,
        "benchmarked": run_benchmark,
        "diagnosed_at": datetime.now(timezone.utc).isoformat(),
        "is_bundled": bool(info.get("is_bundled")),
        "source": info.get("source", "missing"),
        "ffmpeg_path": ffmpeg_path,
        "ffprobe_path": ffprobe_path,
        "ffmpeg_version": ff_ver,
        "ffprobe_version": fp_ver,
        "ffmpeg_first_ms": ff_first_ms,
        "ffmpeg_warm_ms": ff_warm_ms,
        "ffprobe_ms": fp_ms,
        "previous_warm_ms": previous_warm_ms,
        "delta_ms": delta_ms,
        "perf_status": perf_status,
        "thresholds_ms": {
            "normal_max": LATENCY_NORMAL_MAX_MS,
            "slow_max": LATENCY_SLOW_MAX_MS,
        },
        "motw": motw,
        "integrity": integrity,
        "can_unblock": can_unblock,
        "findings": findings,
        "suggestions": suggestions,
    }
