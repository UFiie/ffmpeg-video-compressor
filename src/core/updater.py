# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""应用内 FFmpeg 手动检查更新、SHA-256 校验安装、版本信息缓存与一键回滚模块（零第三方依赖）。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from ..version import APP_NAME, APP_VERSION
from . import get_project_root, get_subprocess_kwargs, resolve_binary
from .config_store import load_config, update_config, update_config_section

RELEASE_VERSION_URL = "https://www.gyan.dev/ffmpeg/builds/release-version"
RELEASE_ZIP_URL = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"
RELEASE_SHA256_URL = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip.sha256"
DOWNLOAD_PAGE_URL = "https://www.gyan.dev/ffmpeg/builds/"

USER_AGENT = f"{APP_NAME}/{APP_VERSION} (Windows; FFmpeg Updater)"
CHUNK_SIZE = 64 * 1024
FFMPEG_VERSION_CACHE_SCHEMA = 1
BACKUP_META_FILENAME = "backup_meta.json"
BACKUP_META_SCHEMA_VERSION = 1

UpdateProgressCallback = Callable[[dict[str, Any]], None]


def get_bin_dir() -> Path:
    return get_project_root() / "bin"


def get_backup_dir() -> Path:
    return get_bin_dir() / "backup"


def _file_cache_fingerprint(binary_path: str | Path | None) -> dict[str, Any] | None:
    """获取文件大小与修改时间指纹（仅用于版本信息性能缓存失效，绝不作为安全完整性验证依据）。"""
    if not binary_path:
        return None
    try:
        p = Path(binary_path).resolve()
        st = p.stat()
        return {
            "path": os.path.normcase(str(p)),
            "size": int(st.st_size),
            "mtime_ns": int(st.st_mtime_ns),
        }
    except OSError:
        return None


def _probe_binary_version_timed(
    binary_path: str | Path, timeout_sec: float = 6.0
) -> tuple[bool, str, str, float]:
    """执行 `<bin> -version`，返回 (可执行, 主版本号, 原始版本串, 耗时 ms)。"""
    p = Path(binary_path)
    if not p.is_file():
        return False, "", "", 0.0
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            [str(p), "-version"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
            **get_subprocess_kwargs(),
        )
        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        if proc.returncode != 0:
            return False, "", "", elapsed_ms
        first_line = (proc.stdout or "").splitlines()[0].strip() if proc.stdout else ""
        # 典型输出: "ffmpeg version 8.1.1-essentials_build-www.gyan.dev Copyright ..."
        m = re.search(r"version\s+([^\s]+)", first_line, re.IGNORECASE)
        raw_ver = m.group(1) if m else ""
        short_m = re.match(r"(\d+(?:\.\d+)+)", raw_ver)
        short_ver = short_m.group(1) if short_m else raw_ver
        return bool(short_ver), short_ver, raw_ver, elapsed_ms
    except (OSError, subprocess.TimeoutExpired, IndexError):
        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        return False, "", "", elapsed_ms


def _probe_binary_version(binary_path: str | Path, timeout_sec: float = 6.0) -> tuple[bool, str, str]:
    """执行 `<bin> -version`，返回 (可执行, 主版本号, 原始首行)。"""
    ok, short_ver, raw_ver, _ = _probe_binary_version_timed(binary_path, timeout_sec=timeout_sec)
    return ok, short_ver, raw_ver


def parse_version_tuple(version_str: str) -> tuple[int, ...]:
    """将语义版本号（如 '8.1.1' 或 '9.1'）转为可比较整数元组。"""
    m = re.match(r"\s*v?(\d+(?:\.\d+)*)", version_str or "")
    if not m:
        return ()
    return tuple(int(part) for part in m.group(1).split("."))


def is_newer_version(latest: str, current: str) -> bool:
    """判断 latest 是否严格高于 current。"""
    t_latest = parse_version_tuple(latest)
    t_current = parse_version_tuple(current)
    if not t_latest:
        return False
    if not t_current:
        return latest.strip() != current.strip()
    max_len = max(len(t_latest), len(t_current))
    p_latest = t_latest + (0,) * (max_len - len(t_latest))
    p_current = t_current + (0,) * (max_len - len(t_current))
    return p_latest > p_current


def _entry_matches_fp(entry: Any, fp: dict[str, Any] | None) -> bool:
    if not isinstance(entry, dict) or fp is None:
        return False
    return (
        entry.get("path") == fp["path"]
        and entry.get("size") == fp["size"]
        and entry.get("mtime_ns") == fp["mtime_ns"]
        and entry.get("available") is True
        and bool(entry.get("version"))
    )


def _backup_entry_matches(
    entry: Any,
    bk_ff_fp: dict[str, Any] | None,
    bk_fp_fp: dict[str, Any] | None,
) -> bool:
    if not isinstance(entry, dict) or bk_ff_fp is None or bk_fp_fp is None:
        return False
    return (
        entry.get("has_backup") is True
        and entry.get("ffmpeg_fp") == bk_ff_fp
        and entry.get("ffprobe_fp") == bk_fp_fp
        and isinstance(entry.get("backup_version"), str)
    )


def invalidate_ffmpeg_version_cache(config_path: Path | None = None) -> None:
    """主动失效 config.json 中的 FFmpeg / FFprobe 版本缓存。"""

    def _clear(root: dict[str, Any]) -> None:
        root.pop("ffmpeg_version_cache", None)

    update_config(_clear, config_path=config_path)


def get_ffmpeg_info(
    *,
    use_cache: bool = True,
    allow_probe: bool = True,
    config_path: Path | None = None,
) -> dict[str, Any]:
    """读取本机当前 FFmpeg/FFprobe 版本、来源（bin/ 或 PATH）及备份状态（纯本地，不联网）。

    - use_cache=True 时基于 (path, size, mtime_ns) 复用缓存，缓存命中零子进程。
    - allow_probe=False 时缓存未命中不启动子进程，立即返回 probing=True 骨架供后台异步刷新。
    """
    bin_dir = get_bin_dir()
    backup_dir = get_backup_dir()

    try:
        ffmpeg_path = resolve_binary("ffmpeg")
    except FileNotFoundError:
        ffmpeg_path = ""

    try:
        ffprobe_path = resolve_binary("ffprobe")
    except FileNotFoundError:
        ffprobe_path = ""

    is_bundled = False
    if ffmpeg_path:
        try:
            is_bundled = Path(ffmpeg_path).resolve().parent == bin_dir.resolve()
        except OSError:
            is_bundled = False
    source = "bundled" if is_bundled else ("system_path" if ffmpeg_path else "missing")

    ff_fp = _file_cache_fingerprint(ffmpeg_path) if ffmpeg_path else None
    fp_fp = _file_cache_fingerprint(ffprobe_path) if ffprobe_path else None

    backup_ffmpeg = backup_dir / "ffmpeg.exe"
    backup_ffprobe = backup_dir / "ffprobe.exe"
    has_backup = backup_ffmpeg.is_file() and backup_ffprobe.is_file()
    bk_ff_fp = _file_cache_fingerprint(backup_ffmpeg) if has_backup else None
    bk_fp_fp = _file_cache_fingerprint(backup_ffprobe) if has_backup else None

    cache_raw = load_config(config_path).get("ffmpeg_version_cache") if use_cache else None
    cache_ok = isinstance(cache_raw, dict) and cache_raw.get("schema_version") == FFMPEG_VERSION_CACHE_SCHEMA
    cached_ff = cache_raw.get("ffmpeg") if cache_ok else None
    cached_fp = cache_raw.get("ffprobe") if cache_ok else None
    cached_bk = cache_raw.get("backup") if cache_ok else None

    ff_hit = (not ffmpeg_path) or _entry_matches_fp(cached_ff, ff_fp)
    fp_hit = (not ffprobe_path) or _entry_matches_fp(cached_fp, fp_fp)
    bk_hit = (not has_backup) or _backup_entry_matches(cached_bk, bk_ff_fp, bk_fp_fp)

    all_hit = bool(use_cache and ff_hit and fp_hit and bk_hit)

    if not all_hit and not allow_probe:
        # 非阻塞快路径：返回已有命中项或骨架，由后台线程异步执行 -version 探测
        cur_ff_ver = cached_ff.get("version") if (ff_hit and isinstance(cached_ff, dict)) else ("检测中..." if ffmpeg_path else "未知")
        cur_ff_raw = cached_ff.get("raw_version", "") if (ff_hit and isinstance(cached_ff, dict)) else ""
        cur_fp_ver = cached_fp.get("version") if (fp_hit and isinstance(cached_fp, dict)) else ("检测中..." if ffprobe_path else "未知")
        cur_fp_raw = cached_fp.get("raw_version", "") if (fp_hit and isinstance(cached_fp, dict)) else ""
        cur_bk_ver = cached_bk.get("backup_version", "") if (bk_hit and isinstance(cached_bk, dict)) else ""
        return {
            "available": bool(ffmpeg_path),
            "version": cur_ff_ver or "未知",
            "raw_version": cur_ff_raw,
            "ffmpeg_path": ffmpeg_path,
            "ffprobe_available": bool(ffprobe_path),
            "ffprobe_version": cur_fp_ver or "未知",
            "ffprobe_raw_version": cur_fp_raw,
            "ffprobe_path": ffprobe_path,
            "is_bundled": is_bundled,
            "source": source,
            "bin_dir": str(bin_dir),
            "has_backup": has_backup,
            "backup_version": cur_bk_ver,
            "download_page_url": DOWNLOAD_PAGE_URL,
            "from_cache": False,
            "probing": True,
            "ffmpeg_probe_ms": 0.0,
            "ffprobe_probe_ms": 0.0,
            "last_ffmpeg_probe_ms": float(cached_ff.get("probe_ms", 0.0)) if isinstance(cached_ff, dict) else 0.0,
            "last_ffprobe_probe_ms": float(cached_fp.get("probe_ms", 0.0)) if isinstance(cached_fp, dict) else 0.0,
            "subprocess_count": 0,
        }

    subprocess_count = 0
    now_iso = datetime.now(timezone.utc).isoformat()
    cache_dirty = False

    # 1. FFmpeg 版本
    if not ffmpeg_path:
        ok_ff, ver_ff, raw_ff, ff_ms, last_ff_ms = False, "", "", 0.0, 0.0
        new_ff_entry = None
    elif use_cache and ff_hit and isinstance(cached_ff, dict):
        ok_ff = True
        ver_ff = str(cached_ff.get("version") or "")
        raw_ff = str(cached_ff.get("raw_version") or "")
        ff_ms = 0.0
        last_ff_ms = float(cached_ff.get("probe_ms") or 0.0)
        new_ff_entry = cached_ff
    else:
        ok_ff, ver_ff, raw_ff, ff_ms = _probe_binary_version_timed(ffmpeg_path)
        last_ff_ms = ff_ms
        subprocess_count += 1
        new_ff_entry = {
            **(ff_fp or {}),
            "available": ok_ff,
            "version": ver_ff,
            "raw_version": raw_ff,
            "is_bundled": is_bundled,
            "source": source,
            "probe_ms": ff_ms,
            "cached_at": now_iso,
        }
        cache_dirty = True

    # 2. FFprobe 版本
    if not ffprobe_path:
        ok_fp, ver_fp, raw_fp, fp_ms, last_fp_ms = False, "", "", 0.0, 0.0
        new_fp_entry = None
    elif use_cache and fp_hit and isinstance(cached_fp, dict):
        ok_fp = True
        ver_fp = str(cached_fp.get("version") or "")
        raw_fp = str(cached_fp.get("raw_version") or "")
        fp_ms = 0.0
        last_fp_ms = float(cached_fp.get("probe_ms") or 0.0)
        new_fp_entry = cached_fp
    else:
        ok_fp, ver_fp, raw_fp, fp_ms = _probe_binary_version_timed(ffprobe_path)
        last_fp_ms = fp_ms
        subprocess_count += 1
        new_fp_entry = {
            **(fp_fp or {}),
            "available": ok_fp,
            "version": ver_fp,
            "raw_version": raw_fp,
            "probe_ms": fp_ms,
            "cached_at": now_iso,
        }
        cache_dirty = True

    # 3. 备份版本
    if not has_backup:
        backup_version = ""
        new_bk_entry = {
            "has_backup": False,
            "backup_version": "",
            "cached_at": now_iso,
        }
        if isinstance(cached_bk, dict) and cached_bk.get("has_backup"):
            cache_dirty = True
    elif use_cache and bk_hit and isinstance(cached_bk, dict):
        backup_version = str(cached_bk.get("backup_version") or "")
        new_bk_entry = cached_bk
    else:
        _, backup_version, _, bk_ms = _probe_binary_version_timed(backup_ffmpeg)
        subprocess_count += 1
        new_bk_entry = {
            "has_backup": True,
            "ffmpeg_fp": bk_ff_fp,
            "ffprobe_fp": bk_fp_fp,
            "backup_version": backup_version,
            "probe_ms": bk_ms,
            "cached_at": now_iso,
        }
        cache_dirty = True

    if cache_dirty:
        def _save_cache(sec: dict[str, Any]) -> None:
            sec["schema_version"] = FFMPEG_VERSION_CACHE_SCHEMA
            sec["cached_at"] = now_iso
            if new_ff_entry is not None:
                sec["ffmpeg"] = new_ff_entry
            else:
                sec.pop("ffmpeg", None)
            if new_fp_entry is not None:
                sec["ffprobe"] = new_fp_entry
            else:
                sec.pop("ffprobe", None)
            sec["backup"] = new_bk_entry

        try:
            update_config_section("ffmpeg_version_cache", _save_cache, config_path=config_path)
        except OSError:
            # 只读目录等环境下缓存写入失败不影响正常返回
            pass

    return {
        "available": ok_ff,
        "version": ver_ff or "未知",
        "raw_version": raw_ff,
        "ffmpeg_path": ffmpeg_path,
        "ffprobe_available": ok_fp,
        "ffprobe_version": ver_fp or "未知",
        "ffprobe_raw_version": raw_fp,
        "ffprobe_path": ffprobe_path,
        "is_bundled": is_bundled,
        "source": source,
        "bin_dir": str(bin_dir),
        "has_backup": has_backup,
        "backup_version": backup_version,
        "download_page_url": DOWNLOAD_PAGE_URL,
        "from_cache": all_hit,
        "probing": False,
        "ffmpeg_probe_ms": ff_ms,
        "ffprobe_probe_ms": fp_ms,
        "last_ffmpeg_probe_ms": last_ff_ms,
        "last_ffprobe_probe_ms": last_fp_ms,
        "subprocess_count": subprocess_count,
    }


def _http_get_text(url: str, timeout_sec: float = 10.0) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        return resp.read().decode("utf-8", errors="replace").strip()


def check_ffmpeg_update(timeout_sec: float = 10.0) -> dict[str, Any]:
    """手动联网查询 gyan.dev 最新 FFmpeg 正式版版本号。"""
    info = get_ffmpeg_info(use_cache=True, allow_probe=True)
    try:
        latest_raw = _http_get_text(RELEASE_VERSION_URL, timeout_sec=timeout_sec)
        latest = latest_raw.splitlines()[0].strip() if latest_raw else ""
        if not latest or not parse_version_tuple(latest):
            return {
                "ok": False,
                **info,
                "latest_version": "",
                "has_update": False,
                "error": f"远端返回版本号格式异常: {latest_raw[:60]}",
            }
        has_update = is_newer_version(latest, info["version"]) if info["available"] else True
        return {
            "ok": True,
            **info,
            "latest_version": latest,
            "has_update": has_update,
            "error": "",
        }
    except urllib.error.URLError as exc:
        return {
            "ok": False,
            **info,
            "latest_version": "",
            "has_update": False,
            "error": f"无法连接更新服务器（{exc.reason}），可点击下方链接在浏览器手动下载。",
        }
    except Exception as exc:
        return {
            "ok": False,
            **info,
            "latest_version": "",
            "has_update": False,
            "error": f"检查更新失败: {exc}",
        }


def _check_dir_writable(target_dir: Path) -> tuple[bool, str]:
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        probe_file = target_dir / f".write_test_{os.getpid()}.tmp"
        probe_file.write_text("ok", encoding="utf-8")
        probe_file.unlink()
        return True, ""
    except OSError as exc:
        return False, f"目录 {target_dir} 无写入权限: {exc}"


def _parse_sha256_text(text: str) -> str:
    m = re.search(r"\b([0-9a-fA-F]{64})\b", text or "")
    return m.group(1).lower() if m else ""


class FFmpegUpdater:
    """流式下载、SHA-256 校验、预检验证、自动备份替换与一键回滚。"""

    def __init__(self) -> None:
        self._cancel_event = threading.Event()

    def cancel(self) -> None:
        self._cancel_event.set()

    def update(
        self,
        on_progress: UpdateProgressCallback | None = None,
        timeout_sec: float = 30.0,
    ) -> dict[str, Any]:
        """下载最新 gyan.dev essentials 静态包并安全替换 bin/ffmpeg.exe 与 bin/ffprobe.exe。"""
        self._cancel_event.clear()
        bin_dir = get_bin_dir()
        backup_dir = get_backup_dir()

        def emit(stage: str, percent: float, message: str, **extra: Any) -> None:
            if on_progress:
                on_progress(
                    {
                        "stage": stage,
                        "percent": round(percent, 1),
                        "message": message,
                        **extra,
                    }
                )

        writable, perm_err = _check_dir_writable(bin_dir)
        if not writable:
            return {"ok": False, "cancelled": False, "error": perm_err}

        try:
            with tempfile.TemporaryDirectory(prefix="vc_ffmpeg_update_") as tmp_str:
                tmp_dir = Path(tmp_str)
                zip_path = tmp_dir / "ffmpeg-release-essentials.zip"

                # 1. 拉取 SHA-256 校验值
                emit("checking", 2.0, "正在获取官方 SHA-256 校验值...")
                sha_text = _http_get_text(RELEASE_SHA256_URL, timeout_sec=15.0)
                expected_sha = _parse_sha256_text(sha_text)
                if not expected_sha:
                    return {
                        "ok": False,
                        "cancelled": False,
                        "error": "未能解析官方 SHA-256 校验值，已中止更新。",
                    }

                if self._cancel_event.is_set():
                    return {"ok": False, "cancelled": True, "error": "已取消下载"}

                # 2. 流式下载 zip 并实时计算 SHA-256、进度与网速
                emit("downloading", 5.0, "正在连接下载服务器...", downloaded_mb=0.0, total_mb=0.0, speed_mbps=0.0)
                req = urllib.request.Request(RELEASE_ZIP_URL, headers={"User-Agent": USER_AGENT})
                hasher = hashlib.sha256()
                downloaded = 0
                t_start = time.perf_counter()
                last_emit = 0.0

                with urllib.request.urlopen(req, timeout=timeout_sec) as resp, zip_path.open("wb") as out_f:
                    total_bytes = int(resp.headers.get("Content-Length") or 0)
                    total_mb = round(total_bytes / (1024 * 1024), 2) if total_bytes > 0 else 0.0

                    while True:
                        if self._cancel_event.is_set():
                            return {"ok": False, "cancelled": True, "error": "已取消下载"}
                        chunk = resp.read(CHUNK_SIZE)
                        if not chunk:
                            break
                        out_f.write(chunk)
                        hasher.update(chunk)
                        downloaded += len(chunk)

                        now = time.perf_counter()
                        if (now - last_emit) >= 0.2:
                            elapsed = max(0.05, now - t_start)
                            speed_mbps = round((downloaded / (1024 * 1024)) / elapsed, 2)
                            dl_mb = round(downloaded / (1024 * 1024), 2)
                            pct = 5.0 + (downloaded / total_bytes) * 75.0 if total_bytes > 0 else 45.0
                            emit(
                                "downloading",
                                min(80.0, pct),
                                f"正在下载 FFmpeg ({dl_mb:.1f} / {total_mb:.1f} MB) · {speed_mbps:.2f} MB/s",
                                downloaded_mb=dl_mb,
                                total_mb=total_mb,
                                speed_mbps=speed_mbps,
                            )
                            last_emit = now

                if self._cancel_event.is_set():
                    return {"ok": False, "cancelled": True, "error": "已取消下载"}

                # 3. 核对 SHA-256 完整性
                emit("verifying_hash", 82.0, "正在校验安装包 SHA-256 完整性...")
                actual_sha = hasher.hexdigest().lower()
                if actual_sha != expected_sha:
                    return {
                        "ok": False,
                        "cancelled": False,
                        "error": f"SHA-256 校验失败（文件可能损坏），已中止替换。\n期望: {expected_sha[:16]}...\n实际: {actual_sha[:16]}...",
                    }

                # 4. 解压 ffmpeg.exe 与 ffprobe.exe 到临时目录
                emit("extracting", 86.0, "正在解压 ffmpeg.exe 与 ffprobe.exe...")
                extracted: dict[str, Path] = {}
                with zipfile.ZipFile(zip_path, "r") as zf:
                    for member in zf.namelist():
                        base = Path(member).name.lower()
                        if base in ("ffmpeg.exe", "ffprobe.exe") and not member.endswith("/"):
                            dst = tmp_dir / base
                            with zf.open(member) as src_f, dst.open("wb") as dst_f:
                                shutil.copyfileobj(src_f, dst_f)
                            extracted[base] = dst

                if "ffmpeg.exe" not in extracted or "ffprobe.exe" not in extracted:
                    return {
                        "ok": False,
                        "cancelled": False,
                        "error": "压缩包中未找到完整的 ffmpeg.exe / ffprobe.exe。",
                    }

                # 5. 在临时目录预跑 -version 验证可执行并计算两个 EXE 的独立 SHA-256
                emit("verifying_bin", 90.0, "正在预检新版可执行文件并计算 SHA-256...")
                ok_ff, new_ver, _ = _probe_binary_version(extracted["ffmpeg.exe"])
                ok_fp, new_fp_ver, _ = _probe_binary_version(extracted["ffprobe.exe"])
                if not ok_ff or not ok_fp:
                    return {
                        "ok": False,
                        "cancelled": False,
                        "error": "新版 FFmpeg 预检失败（无法正常执行 -version），已放弃替换。",
                    }

                from .ffmpeg_health import (
                    compute_file_sha256,
                    get_managed_motw_summary,
                    record_trusted_in_app_update,
                )

                new_ff_sha, new_ff_size, _ = compute_file_sha256(extracted["ffmpeg.exe"])
                new_fp_sha, new_fp_size, _ = compute_file_sha256(extracted["ffprobe.exe"])

                # 6. 备份旧版到 bin/backup/（连同独立 SHA-256 元数据）并替换
                emit("installing", 95.0, f"正在备份旧版并安装 FFmpeg {new_ver}...")
                cur_ff = bin_dir / "ffmpeg.exe"
                cur_fp = bin_dir / "ffprobe.exe"
                backed_up = False
                if cur_ff.is_file() and cur_fp.is_file():
                    backup_dir.mkdir(parents=True, exist_ok=True)
                    _, old_ff_ver, _ = _probe_binary_version(cur_ff)
                    _, old_fp_ver, _ = _probe_binary_version(cur_fp)
                    old_ff_sha, old_ff_size, _ = compute_file_sha256(cur_ff)
                    old_fp_sha, old_fp_size, _ = compute_file_sha256(cur_fp)
                    shutil.copy2(cur_ff, backup_dir / "ffmpeg.exe")
                    shutil.copy2(cur_fp, backup_dir / "ffprobe.exe")
                    meta_payload = {
                        "schema_version": BACKUP_META_SCHEMA_VERSION,
                        "backed_up_at": datetime.now(timezone.utc).isoformat(),
                        "files": {
                            "ffmpeg.exe": {
                                "sha256": old_ff_sha,
                                "size": old_ff_size,
                                "version": old_ff_ver,
                            },
                            "ffprobe.exe": {
                                "sha256": old_fp_sha,
                                "size": old_fp_size,
                                "version": old_fp_ver or old_ff_ver,
                            },
                        },
                    }
                    meta_path = backup_dir / BACKUP_META_FILENAME
                    tmp_meta = backup_dir / f".{BACKUP_META_FILENAME}.tmp"
                    tmp_meta.write_text(
                        json.dumps(meta_payload, indent=2, ensure_ascii=False),
                        encoding="utf-8",
                    )
                    os.replace(tmp_meta, meta_path)
                    backed_up = True

                try:
                    shutil.copy2(extracted["ffmpeg.exe"], cur_ff)
                    shutil.copy2(extracted["ffprobe.exe"], cur_fp)
                    # 验证安装落盘后的实际文件内容与已校验解压文件完全一致
                    inst_ff_sha, _, _ = compute_file_sha256(cur_ff)
                    inst_fp_sha, _, _ = compute_file_sha256(cur_fp)
                    if inst_ff_sha != new_ff_sha or inst_fp_sha != new_fp_sha:
                        raise OSError("安装后文件 SHA-256 复核不一致")
                except OSError as exc:
                    # 替换失败尝试立即恢复旧版
                    if backed_up:
                        try:
                            shutil.copy2(backup_dir / "ffmpeg.exe", cur_ff)
                            shutil.copy2(backup_dir / "ffprobe.exe", cur_fp)
                        except OSError:
                            pass
                    return {
                        "ok": False,
                        "cancelled": False,
                        "error": f"替换 bin/ 文件失败（文件可能被占用或校验异常）: {exc}",
                    }

                # 写入本机当前用户受信任更新记录（不依赖明文 config.json）
                try:
                    record_trusted_in_app_update(
                        bin_dir=bin_dir,
                        ffmpeg_sha256=new_ff_sha,
                        ffmpeg_size=new_ff_size,
                        ffmpeg_version=new_ver,
                        ffprobe_sha256=new_fp_sha,
                        ffprobe_size=new_fp_size,
                        ffprobe_version=new_fp_ver or new_ver,
                        zip_sha256=actual_sha,
                        source="in_app_update",
                    )
                except OSError:
                    pass

                invalidate_ffmpeg_version_cache()
                motw_after = get_managed_motw_summary(bin_dir=bin_dir)
                emit("redetecting", 98.0, "安装完成，正在重新检测硬件编码能力...")
                return {
                    "ok": True,
                    "cancelled": False,
                    "new_version": new_ver,
                    "backed_up": backed_up,
                    "ffmpeg_sha256": new_ff_sha,
                    "ffprobe_sha256": new_fp_sha,
                    "motw_status": motw_after,
                    "error": "",
                }
        except urllib.error.URLError as exc:
            return {
                "ok": False,
                "cancelled": False,
                "error": f"下载失败（网络错误: {exc.reason}），可点击「浏览器打开下载页」手动下载。",
            }
        except zipfile.BadZipFile:
            return {
                "ok": False,
                "cancelled": False,
                "error": "下载的压缩包损坏，无法解压。",
            }
        except Exception as exc:
            return {
                "ok": False,
                "cancelled": False,
                "error": f"更新过程发生异常: {exc}",
            }

    def rollback(self) -> dict[str, Any]:
        """从 bin/backup/ 成对校验并还原上一版本 FFmpeg / FFprobe。"""
        bin_dir = get_bin_dir()
        backup_dir = get_backup_dir()
        bk_ff = backup_dir / "ffmpeg.exe"
        bk_fp = backup_dir / "ffprobe.exe"
        meta_path = backup_dir / BACKUP_META_FILENAME

        if not (bk_ff.is_file() and bk_fp.is_file()):
            return {"ok": False, "error": "未找到完整的成对备份文件（bin/backup/ 缺少 ffmpeg.exe 或 ffprobe.exe）。"}

        writable, perm_err = _check_dir_writable(bin_dir)
        if not writable:
            return {"ok": False, "error": perm_err}

        from .ffmpeg_health import (
            compute_file_sha256,
            get_managed_motw_summary,
            is_pair_in_trusted_sources,
        )

        try:
            bk_ff_sha, _, _ = compute_file_sha256(bk_ff)
            bk_fp_sha, _, _ = compute_file_sha256(bk_fp)
        except OSError as exc:
            return {"ok": False, "error": f"读取备份文件计算 SHA-256 失败: {exc}"}

        # 1. 回滚前严格验证备份文件完整性，防止被篡改或缺失校验记录的不可信回滚
        if meta_path.is_file():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8-sig"))
                files_meta = meta.get("files") if isinstance(meta, dict) else None
                exp_ff = str((files_meta or {}).get("ffmpeg.exe", {}).get("sha256") or "").lower()
                exp_fp = str((files_meta or {}).get("ffprobe.exe", {}).get("sha256") or "").lower()
            except (OSError, json.JSONDecodeError, UnicodeError):
                return {"ok": False, "error": "备份校验记录（backup_meta.json）已损坏，已拒绝回滚。"}
            if not exp_ff or not exp_fp:
                return {"ok": False, "error": "备份校验记录缺少完整 SHA-256，已拒绝回滚。"}
            if bk_ff_sha != exp_ff or bk_fp_sha != exp_fp:
                return {
                    "ok": False,
                    "error": "备份文件 SHA-256 完整性校验失败（文件可能已被修改或损坏），已拒绝回滚。",
                }
        else:
            # 兼容旧版无 backup_meta.json 场景：仅在命中出厂只读清单或本机受信任更新记录时允许回滚
            if not is_pair_in_trusted_sources(bk_ff_sha, bk_fp_sha, bin_dir=bin_dir):
                return {
                    "ok": False,
                    "error": "未找到备份校验记录且备份文件未命中可信校验清单，出于安全考虑已拒绝回滚。",
                }

        # 2. 预检成对可执行性与版本一致性（避免 ffmpeg / ffprobe 版本混用）
        ok_ff, restored_ver, _ = _probe_binary_version(bk_ff)
        ok_fp, restored_fp_ver, _ = _probe_binary_version(bk_fp)
        if not ok_ff or not ok_fp:
            return {"ok": False, "error": "备份文件可执行性预检失败，无法回滚。"}
        if restored_ver and restored_fp_ver and restored_ver != restored_fp_ver:
            return {
                "ok": False,
                "error": f"备份目录中 ffmpeg ({restored_ver}) 与 ffprobe ({restored_fp_ver}) 版本不一致，已拒绝混用回滚。",
            }

        cur_ff = bin_dir / "ffmpeg.exe"
        cur_fp = bin_dir / "ffprobe.exe"

        # 3. 暂存当前版本以保证成对替换失败时可完整回退
        try:
            with tempfile.TemporaryDirectory(prefix="vc_ff_rb_") as rb_tmp:
                rb_dir = Path(rb_tmp)
                had_cur = cur_ff.is_file() and cur_fp.is_file()
                if had_cur:
                    shutil.copy2(cur_ff, rb_dir / "ffmpeg.exe")
                    shutil.copy2(cur_fp, rb_dir / "ffprobe.exe")
                try:
                    shutil.copy2(bk_ff, cur_ff)
                    shutil.copy2(bk_fp, cur_fp)
                    inst_ff_sha, _, _ = compute_file_sha256(cur_ff)
                    inst_fp_sha, _, _ = compute_file_sha256(cur_fp)
                    if inst_ff_sha != bk_ff_sha or inst_fp_sha != bk_fp_sha:
                        raise OSError("回滚后文件 SHA-256 复核不一致")
                except OSError:
                    if had_cur:
                        try:
                            shutil.copy2(rb_dir / "ffmpeg.exe", cur_ff)
                            shutil.copy2(rb_dir / "ffprobe.exe", cur_fp)
                        except OSError:
                            pass
                    raise

            # 还原后清理旧备份及元数据，避免界面反复提示回滚到相同版本
            bk_ff.unlink(missing_ok=True)
            bk_fp.unlink(missing_ok=True)
            meta_path.unlink(missing_ok=True)
            try:
                backup_dir.rmdir()
            except OSError:
                pass
            invalidate_ffmpeg_version_cache()
            motw_after = get_managed_motw_summary(bin_dir=bin_dir)
            return {
                "ok": True,
                "restored_version": restored_ver,
                "ffmpeg_sha256": bk_ff_sha,
                "ffprobe_sha256": bk_fp_sha,
                "motw_status": motw_after,
                "error": "",
            }
        except OSError as exc:
            return {"ok": False, "error": f"回滚替换失败（文件可能被占用）: {exc}"}
