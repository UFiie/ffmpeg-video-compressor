# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""应用内自动更新模块：GitHub Release 检测、流式下载校验、安全解压与带原生进度窗的外部替换脚本。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from ..version import (
    APP_DISPLAY_NAME,
    APP_NAME,
    APP_TAG,
    APP_VERSION,
    GITHUB_LATEST_RELEASE_API,
    GITHUB_RELEASES_URL,
    GITHUB_REPO_URL,
)
from . import get_project_root
from .updater import is_newer_version, parse_version_tuple

USER_AGENT = f"{APP_NAME}/{APP_VERSION} (Windows; App Updater)"
CHUNK_SIZE = 64 * 1024
CHECK_CACHE_TTL_SEC = 300.0

STAGING_DIR_NAME = "_update_staging"
BACKUP_DIR_NAME = "_update_backup"
READY_FILE_NAME = "ready.json"
APPLY_SCRIPT_NAME = "apply_update.ps1"
SUCCESS_NOTICE_FILE = "_update_success.json"
ERROR_LOG_FILE = "_update_error.log"

AppUpdateProgressCallback = Callable[[dict[str, Any]], None]

_check_cache_lock = threading.Lock()
_check_cache_time: float = 0.0
_check_cache_data: dict[str, Any] | None = None


def is_frozen_app() -> bool:
    return bool(getattr(sys, "frozen", False))


def get_app_dir() -> Path:
    return get_project_root()


def get_staging_dir() -> Path:
    return get_app_dir() / STAGING_DIR_NAME


def get_backup_dir() -> Path:
    return get_app_dir() / BACKUP_DIR_NAME


def _check_dir_writable(target_dir: Path) -> tuple[bool, str]:
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        probe = target_dir / f".app_update_write_test_{os.getpid()}.tmp"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return True, ""
    except OSError as exc:
        return False, f"程序所在目录无写入权限（{target_dir}）：{exc}。请将便携目录移至非系统受保护目录，或点击「浏览器下载页」手动更新。"


def _parse_sha256_digest(raw: str) -> str:
    m = re.search(r"([0-9a-fA-F]{64})", raw or "")
    return m.group(1).lower() if m else ""


def _safe_rmtree(path: Path) -> None:
    if not path.exists():
        return
    try:
        shutil.rmtree(path, ignore_errors=True)
    except OSError:
        pass


def _select_release_asset(assets: list[dict[str, Any]]) -> dict[str, Any] | None:
    """从 Release 资产中选择最适合的应用更新包（优先轻量 app.zip，其次完整 portable.zip，再其次任意 zip）。"""
    zips = [
        a for a in assets
        if isinstance(a, dict)
        and str(a.get("name") or "").lower().endswith(".zip")
        and str(a.get("browser_download_url") or "").startswith("https://")
    ]
    if not zips:
        return None

    # 1. 优先不含 bin/ 的轻量更新包（命名含 -app.zip 或 _app.zip）
    for a in zips:
        name = str(a.get("name") or "").lower()
        if re.search(r"[-_]app\.zip$", name):
            return {**a, "_is_lightweight": True}

    # 2. 回退到完整便携版（命名含 portable）
    for a in zips:
        name = str(a.get("name") or "").lower()
        if "portable" in name:
            return {**a, "_is_lightweight": False}

    # 3. 兜底取第一个 zip
    return {**zips[0], "_is_lightweight": False}


def _find_sha256_sidecar_url(assets: list[dict[str, Any]], asset_name: str) -> str:
    target = f"{asset_name.lower()}.sha256"
    for a in assets:
        if isinstance(a, dict) and str(a.get("name") or "").lower() == target:
            url = str(a.get("browser_download_url") or "")
            if url.startswith("https://"):
                return url
    return ""


def _validate_payload_root(payload_root: Path) -> tuple[bool, str]:
    exe = payload_root / f"{APP_NAME}.exe"
    internal = payload_root / "_internal"
    ui_index = internal / "src" / "ui" / "index.html"
    if not exe.is_file() or exe.stat().st_size < 100 * 1024:
        return False, f"更新包缺少有效的主程序 {APP_NAME}.exe。"
    if not internal.is_dir():
        return False, "更新包缺少 _internal 运行时目录。"
    if not ui_index.is_file():
        return False, "更新包前端资源不完整（缺少 _internal/src/ui/index.html）。"
    return True, ""


def _locate_payload_root(extracted_dir: Path) -> Path | None:
    """兼容两种 zip 结构：直接平铺 Velo.exe 或外包一层 Velo/ 目录。"""
    if (extracted_dir / f"{APP_NAME}.exe").is_file():
        return extracted_dir
    for child in extracted_dir.iterdir():
        if child.is_dir() and (child / f"{APP_NAME}.exe").is_file():
            return child
    return None


def get_ready_update() -> dict[str, Any] | None:
    """检查本地是否已有下载校验完毕、待用户确认重启的更新包。"""
    staging = get_staging_dir()
    ready_path = staging / READY_FILE_NAME
    if not ready_path.is_file():
        return None
    try:
        data = json.loads(ready_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        target_ver = str(data.get("target_version") or "").strip()
        payload_root = Path(str(data.get("payload_root") or ""))
        if not target_ver or not is_newer_version(target_ver, APP_VERSION):
            # 当前运行版本已不低于暂存版本，自动清理过期暂存
            _safe_rmtree(staging)
            return None
        ok, _ = _validate_payload_root(payload_root)
        if not ok:
            return None
        return {
            "target_version": target_ver,
            "target_tag": str(data.get("target_tag") or f"v{target_ver}"),
            "release_name": str(data.get("release_name") or f"{APP_DISPLAY_NAME} v{target_ver}"),
            "release_notes": str(data.get("release_notes") or ""),
            "release_url": str(data.get("release_url") or GITHUB_RELEASES_URL),
            "payload_root": str(payload_root),
            "is_lightweight": bool(data.get("is_lightweight", False)),
            "prepared_at": str(data.get("prepared_at") or ""),
        }
    except (OSError, ValueError, TypeError):
        return None


def clear_staged_update() -> None:
    _safe_rmtree(get_staging_dir())


def consume_startup_update_notice() -> dict[str, Any] | None:
    """应用启动时读取并清理上次替换留下的成功/失败标记，并在新版成功启动后清理备份目录。"""
    app_dir = get_app_dir()
    success_file = app_dir / SUCCESS_NOTICE_FILE
    error_file = app_dir / ERROR_LOG_FILE

    if success_file.is_file():
        notice: dict[str, Any] | None = None
        try:
            raw = json.loads(success_file.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict):
                notice = {
                    "type": "success",
                    "from_version": str(raw.get("from_version") or ""),
                    "to_version": str(raw.get("to_version") or APP_TAG),
                    "updated_at": str(raw.get("updated_at") or ""),
                }
        except (OSError, ValueError):
            notice = {"type": "success", "from_version": "", "to_version": APP_TAG, "updated_at": ""}
        finally:
            try:
                success_file.unlink(missing_ok=True)
            except OSError:
                pass
            # 新版已确认成功运行，此时再清理旧版备份与暂存目录最安全
            _safe_rmtree(get_staging_dir())
            _safe_rmtree(get_backup_dir())
        return notice

    if error_file.is_file():
        msg = ""
        try:
            msg = error_file.read_text(encoding="utf-8-sig", errors="replace").strip()
        except OSError:
            msg = "替换更新文件时发生未知错误，已回滚至原版本。"
        finally:
            try:
                error_file.unlink(missing_ok=True)
            except OSError:
                pass
        return {
            "type": "error",
            "message": msg[:1200] if msg else "替换更新文件失败，已自动回滚至原版本。",
        }

    # 如果当前已手动覆盖成更新版本，顺手清理残留的旧备份/过期暂存
    ready = get_ready_update()
    if ready is None and get_backup_dir().exists():
        _safe_rmtree(get_backup_dir())
    return None


def get_app_info() -> dict[str, Any]:
    """读取本地应用版本、运行模式及是否已有待重启更新（纯本地，不联网）。"""
    return {
        "app_name": APP_DISPLAY_NAME,
        "current_version": APP_VERSION,
        "current_tag": APP_TAG,
        "is_frozen": is_frozen_app(),
        "app_dir": str(get_app_dir()),
        "repo_url": GITHUB_REPO_URL,
        "releases_url": GITHUB_RELEASES_URL,
        "ready_update": get_ready_update(),
    }


def check_app_update(force: bool = False, timeout_sec: float = 12.0) -> dict[str, Any]:
    """手动联网查询 GitHub Releases 最新正式版（带 5 分钟短时缓存防限流）。"""
    global _check_cache_time, _check_cache_data
    info = get_app_info()
    now = time.monotonic()

    if not force:
        with _check_cache_lock:
            if _check_cache_data is not None and (now - _check_cache_time) < CHECK_CACHE_TTL_SEC:
                return {**_check_cache_data, **info, "cached": True}

    req = urllib.request.Request(
        GITHUB_LATEST_RELEASE_API,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/vnd.github+json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        if exc.code == 403:
            err = "GitHub API 访问频率受限（每小时匿名限 60 次），请稍后再试或点击「浏览器下载页」查看。"
        elif exc.code == 404:
            err = "未在 GitHub 仓库找到正式发布的 Release。"
        else:
            err = f"查询 GitHub Release 失败（HTTP {exc.code}），可点击「浏览器下载页」手动查看。"
        return {"ok": False, **info, "has_update": False, "error": err}
    except urllib.error.URLError as exc:
        return {
            "ok": False,
            **info,
            "has_update": False,
            "error": f"无法连接 GitHub（{exc.reason}），请检查网络/代理或点击「浏览器下载页」手动下载。",
        }
    except Exception as exc:
        return {
            "ok": False,
            **info,
            "has_update": False,
            "error": f"检查更新失败：{exc}",
        }

    if not isinstance(payload, dict):
        return {"ok": False, **info, "has_update": False, "error": "GitHub 返回数据格式异常。"}

    latest_tag = str(payload.get("tag_name") or "").strip()
    latest_ver = latest_tag.lstrip("vV")
    if not latest_ver or not parse_version_tuple(latest_ver):
        return {
            "ok": False,
            **info,
            "has_update": False,
            "error": f"远端版本号格式异常：{latest_tag or '空'}",
        }

    assets = payload.get("assets") if isinstance(payload.get("assets"), list) else []
    selected = _select_release_asset(assets)
    asset_name = str(selected.get("name") or "") if selected else ""
    asset_url = str(selected.get("browser_download_url") or "") if selected else ""
    asset_size = int(selected.get("size") or 0) if selected else 0
    asset_sha256 = _parse_sha256_digest(str(selected.get("digest") or "")) if selected else ""
    sha_sidecar_url = _find_sha256_sidecar_url(assets, asset_name) if selected and not asset_sha256 else ""
    is_lightweight = bool(selected.get("_is_lightweight", False)) if selected else False

    has_update = is_newer_version(latest_ver, APP_VERSION)
    result = {
        "ok": True,
        **info,
        "latest_version": latest_ver,
        "latest_tag": latest_tag or f"v{latest_ver}",
        "has_update": has_update,
        "release_name": str(payload.get("name") or f"{APP_DISPLAY_NAME} {latest_tag}"),
        "release_notes": str(payload.get("body") or "").strip(),
        "release_url": str(payload.get("html_url") or GITHUB_RELEASES_URL),
        "published_at": str(payload.get("published_at") or ""),
        "asset_name": asset_name,
        "asset_url": asset_url,
        "asset_size": asset_size,
        "asset_size_mb": round(asset_size / (1024 * 1024), 2) if asset_size > 0 else 0.0,
        "asset_sha256": asset_sha256,
        "sha_sidecar_url": sha_sidecar_url,
        "is_lightweight": is_lightweight,
        "cached": False,
        "error": "",
    }

    with _check_cache_lock:
        _check_cache_time = time.monotonic()
        _check_cache_data = dict(result)
    return result


class AppUpdater:
    """流式下载、SHA-256 校验、安全解压预检（完成后进入 ready_to_restart 等待用户确认）。"""

    def __init__(self) -> None:
        self._cancel_event = threading.Event()

    def cancel(self) -> None:
        self._cancel_event.set()

    def prepare_update(
        self,
        release_info: dict[str, Any] | None = None,
        on_progress: AppUpdateProgressCallback | None = None,
        timeout_sec: float = 30.0,
    ) -> dict[str, Any]:
        """下载并准备新版本到 _update_staging/，绝不自动重启。"""
        self._cancel_event.clear()

        def emit(stage: str, percent: float, message: str, **extra: Any) -> None:
            if on_progress:
                on_progress(
                    {
                        "stage": stage,
                        "percent": round(max(0.0, min(100.0, percent)), 1),
                        "message": message,
                        **extra,
                    }
                )

        if not is_frozen_app():
            return {
                "ok": False,
                "cancelled": False,
                "error": "当前为源码开发运行模式，已禁用自动原地覆盖；请使用 git pull 或从 GitHub Release 下载便携版。",
            }

        app_dir = get_app_dir()
        writable, perm_err = _check_dir_writable(app_dir)
        if not writable:
            return {"ok": False, "cancelled": False, "error": perm_err}

        info = release_info if isinstance(release_info, dict) and release_info.get("asset_url") else None
        if info is None:
            emit("checking", 2.0, "正在查询最新版本信息...")
            checked = check_app_update(force=True)
            if not checked.get("ok"):
                return {"ok": False, "cancelled": False, "error": checked.get("error") or "检查更新失败"}
            if not checked.get("has_update"):
                return {"ok": False, "cancelled": False, "error": f"当前 {APP_TAG} 已是最新版本，无需更新。"}
            info = checked

        asset_url = str(info.get("asset_url") or "")
        asset_name = str(info.get("asset_name") or "update.zip")
        asset_size = int(info.get("asset_size") or 0)
        expected_sha = _parse_sha256_digest(str(info.get("asset_sha256") or ""))
        sha_sidecar_url = str(info.get("sha_sidecar_url") or "")
        target_ver = str(info.get("latest_version") or "").strip()
        target_tag = str(info.get("latest_tag") or f"v{target_ver}").strip()
        is_lightweight = bool(info.get("is_lightweight", False))

        if not asset_url.startswith("https://"):
            return {
                "ok": False,
                "cancelled": False,
                "error": "该 Release 未提供可用的 Windows .zip 更新包，请点击「浏览器下载页」手动查看。",
            }

        if not target_ver or not is_newer_version(target_ver, APP_VERSION):
            return {"ok": False, "cancelled": False, "error": f"当前 {APP_TAG} 已不低于目标版本 {target_tag}。"}

        # 检查同盘剩余空间（至少为压缩包 3 倍且不低于 120 MB）
        try:
            free_bytes = shutil.disk_usage(app_dir).free
            required_bytes = max(asset_size * 3, 120 * 1024 * 1024)
            if free_bytes < required_bytes:
                need_mb = required_bytes / (1024 * 1024)
                free_mb = free_bytes / (1024 * 1024)
                return {
                    "ok": False,
                    "cancelled": False,
                    "error": f"磁盘剩余空间不足（可用 {free_mb:.0f} MB，至少需要 {need_mb:.0f} MB）。",
                }
        except OSError:
            pass

        staging_dir = get_staging_dir()
        _safe_rmtree(staging_dir)
        staging_dir.mkdir(parents=True, exist_ok=True)
        zip_path = staging_dir / asset_name
        extracted_dir = staging_dir / "extracted"

        try:
            # 1. 若 Release API 未附带 digest 但存在 .sha256 伴随文件，则拉取
            if not expected_sha and sha_sidecar_url.startswith("https://"):
                emit("checking", 3.0, "正在获取更新包 SHA-256 校验值...")
                try:
                    s_req = urllib.request.Request(sha_sidecar_url, headers={"User-Agent": USER_AGENT})
                    with urllib.request.urlopen(s_req, timeout=12.0) as s_resp:
                        expected_sha = _parse_sha256_digest(s_resp.read().decode("utf-8", errors="replace"))
                except Exception:
                    expected_sha = ""

            if not expected_sha:
                _safe_rmtree(staging_dir)
                return {
                    "ok": False,
                    "cancelled": False,
                    "error": (
                        "该 Release 未提供官方 SHA-256 校验值（缺少 digest 及 .sha256 文件），"
                        "出于安全考虑已中止自动更新。请点击「浏览器下载页」核验后手动更新。"
                    ),
                }

            if self._cancel_event.is_set():
                _safe_rmtree(staging_dir)
                return {"ok": False, "cancelled": True, "error": "已取消下载"}

            # 2. 流式下载 zip（0% -> 75%）
            emit(
                "downloading",
                4.0,
                f"正在连接下载服务器（{asset_name}）...",
                downloaded_mb=0.0,
                total_mb=round(asset_size / (1024 * 1024), 2) if asset_size > 0 else 0.0,
                speed_mbps=0.0,
                eta_sec=None,
            )

            req = urllib.request.Request(asset_url, headers={"User-Agent": USER_AGENT})
            hasher = hashlib.sha256()
            downloaded = 0
            t_start = time.perf_counter()
            last_emit = 0.0

            with urllib.request.urlopen(req, timeout=timeout_sec) as resp, zip_path.open("wb") as out_f:
                header_len = int(resp.headers.get("Content-Length") or 0)
                total_bytes = header_len if header_len > 0 else asset_size
                total_mb = round(total_bytes / (1024 * 1024), 2) if total_bytes > 0 else 0.0

                while True:
                    if self._cancel_event.is_set():
                        break
                    chunk = resp.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    out_f.write(chunk)
                    hasher.update(chunk)
                    downloaded += len(chunk)

                    now = time.perf_counter()
                    if (now - last_emit) >= 0.15:
                        elapsed = max(0.05, now - t_start)
                        speed_bps = downloaded / elapsed
                        speed_mbps = round(speed_bps / (1024 * 1024), 2)
                        dl_mb = round(downloaded / (1024 * 1024), 2)
                        if total_bytes > 0:
                            pct = 4.0 + (downloaded / total_bytes) * 71.0
                            rem_bytes = max(0, total_bytes - downloaded)
                            eta_sec = round(rem_bytes / speed_bps, 1) if speed_bps > 1024 else None
                            eta_txt = f" · 剩余约 {int(round(eta_sec))}s" if eta_sec is not None else ""
                            msg = f"正在下载 {target_tag} ({dl_mb:.1f} / {total_mb:.1f} MB) · {speed_mbps:.2f} MB/s{eta_txt}"
                        else:
                            pct = 40.0
                            eta_sec = None
                            msg = f"正在下载 {target_tag} ({dl_mb:.1f} MB) · {speed_mbps:.2f} MB/s"
                        emit(
                            "downloading",
                            min(75.0, pct),
                            msg,
                            downloaded_mb=dl_mb,
                            total_mb=total_mb,
                            speed_mbps=speed_mbps,
                            eta_sec=eta_sec,
                        )
                        last_emit = now

            if self._cancel_event.is_set():
                _safe_rmtree(staging_dir)
                return {"ok": False, "cancelled": True, "error": "已取消下载"}

            # 3. 完整性校验（76% -> 82%，严格要求与官方 SHA-256 完全匹配）
            emit("verifying", 77.0, "正在校验更新包 SHA-256 完整性...")
            actual_sha = hasher.hexdigest().lower()
            if not expected_sha or actual_sha != expected_sha:
                _safe_rmtree(staging_dir)
                return {
                    "ok": False,
                    "cancelled": False,
                    "error": (
                        "更新包 SHA-256 校验失败（文件可能损坏或校验值缺失），已中止更新。\n"
                        f"期望：{expected_sha[:16] if expected_sha else '缺失'}...\n实际：{actual_sha[:16]}..."
                    ),
                }

            emit("verifying", 80.0, "正在检查压缩包内部结构与 CRC 完整性...")
            with zipfile.ZipFile(zip_path, "r") as zf:
                bad_member = zf.testzip()
                if bad_member is not None:
                    _safe_rmtree(staging_dir)
                    return {
                        "ok": False,
                        "cancelled": False,
                        "error": f"压缩包内部文件损坏（{bad_member}），已中止更新。",
                    }

                members = zf.infolist()
                total_files = max(1, len(members))
                extracted_dir.mkdir(parents=True, exist_ok=True)
                extracted_root_resolved = extracted_dir.resolve()

                # 4. 安全解压并按文件数回报进度（82% -> 97%）
                last_extract_emit = 0.0
                for idx, member in enumerate(members, start=1):
                    # 防 Zip Slip 路径穿越
                    rel_path = Path(member.filename)
                    if rel_path.is_absolute() or ".." in rel_path.parts:
                        _safe_rmtree(staging_dir)
                        return {
                            "ok": False,
                            "cancelled": False,
                            "error": f"检测到不安全的压缩包路径（{member.filename}），已中止更新。",
                        }
                    target_path = (extracted_dir / rel_path).resolve()
                    try:
                        target_path.relative_to(extracted_root_resolved)
                    except ValueError:
                        _safe_rmtree(staging_dir)
                        return {
                            "ok": False,
                            "cancelled": False,
                            "error": f"检测到非法解压目标路径（{member.filename}），已中止更新。",
                        }

                    if member.is_dir():
                        target_path.mkdir(parents=True, exist_ok=True)
                    else:
                        target_path.parent.mkdir(parents=True, exist_ok=True)
                        with zf.open(member, "r") as src_f, target_path.open("wb") as dst_f:
                            shutil.copyfileobj(src_f, dst_f)

                    now = time.perf_counter()
                    if idx == total_files or (now - last_extract_emit) >= 0.12:
                        pct = 82.0 + (idx / total_files) * 15.0
                        emit(
                            "extracting",
                            min(97.0, pct),
                            f"正在解压更新文件 ({idx} / {total_files})...",
                            extracted_files=idx,
                            total_files=total_files,
                        )
                        last_extract_emit = now

            # 5. 结构预检（98% -> 100%）
            emit("verifying", 98.5, "正在校验新版程序文件完整性...")
            payload_root = _locate_payload_root(extracted_dir)
            if payload_root is None:
                _safe_rmtree(staging_dir)
                return {
                    "ok": False,
                    "cancelled": False,
                    "error": f"更新包中未找到 {APP_NAME}.exe，无法应用更新。",
                }

            ok_payload, payload_err = _validate_payload_root(payload_root)
            if not ok_payload:
                _safe_rmtree(staging_dir)
                return {"ok": False, "cancelled": False, "error": payload_err}

            # 删除已解压完的原始 zip 释放磁盘空间
            try:
                zip_path.unlink(missing_ok=True)
            except OSError:
                pass

            ready_meta = {
                "target_version": target_ver,
                "target_tag": target_tag,
                "release_name": str(info.get("release_name") or f"{APP_DISPLAY_NAME} {target_tag}"),
                "release_notes": str(info.get("release_notes") or ""),
                "release_url": str(info.get("release_url") or GITHUB_RELEASES_URL),
                "payload_root": str(payload_root),
                "is_lightweight": is_lightweight,
                "sha256": actual_sha,
                "prepared_at": datetime.now(timezone.utc).isoformat(),
            }
            (staging_dir / READY_FILE_NAME).write_text(
                json.dumps(ready_meta, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

            emit("ready", 100.0, f"{target_tag} 已准备就绪，请点击「立即重启并更新」完成安装。")
            return {
                "ok": True,
                "cancelled": False,
                "ready_update": get_ready_update(),
                "error": "",
            }
        except urllib.error.URLError as exc:
            _safe_rmtree(staging_dir)
            return {
                "ok": False,
                "cancelled": False,
                "error": f"下载更新失败（网络错误：{exc.reason}），可点击「浏览器下载页」手动下载。",
            }
        except zipfile.BadZipFile:
            _safe_rmtree(staging_dir)
            return {"ok": False, "cancelled": False, "error": "下载的更新压缩包已损坏，无法解压。"}
        except Exception as exc:
            _safe_rmtree(staging_dir)
            return {"ok": False, "cancelled": False, "error": f"准备更新时发生异常：{exc}"}


_APPLY_PS1_TEMPLATE = r'''param(
    [Parameter(Mandatory=$true)][string]$AppDir,
    [Parameter(Mandatory=$true)][string]$PayloadDir,
    [Parameter(Mandatory=$true)][string]$StagingDir,
    [Parameter(Mandatory=$true)][string]$BackupDir,
    [Parameter(Mandatory=$true)][int]$ParentPid,
    [Parameter(Mandatory=$true)][string]$FromVersion,
    [Parameter(Mandatory=$true)][string]$ToVersion,
    [Parameter(Mandatory=$true)][string]$ExeName
)

$ErrorActionPreference = 'Stop'

$uiReady = $false
$form = $null
$lblStatus = $null
$lblPct = $null
$barFill = $null
$barBg = $null
$btnAction = $null
$btnClose = $null
$script:closeAllowed = $false

try {
    Add-Type -AssemblyName System.Windows.Forms
    Add-Type -AssemblyName System.Drawing
    [System.Windows.Forms.Application]::EnableVisualStyles()

    $form = New-Object System.Windows.Forms.Form
    $form.Text = "Velo 更新"
    try {
        $icoCandidates = @(
            (Join-Path $AppDir "_internal\src\ui\app_icon.ico"),
            (Join-Path $AppDir "src\ui\app_icon.ico")
        )
        foreach ($icoPath in $icoCandidates) {
            if (Test-Path -LiteralPath $icoPath -PathType Leaf) {
                $form.Icon = New-Object System.Drawing.Icon($icoPath)
                break
            }
        }
    } catch {}
    $form.Size = New-Object System.Drawing.Size(440, 185)
    $form.StartPosition = [System.Windows.Forms.FormStartPosition]::CenterScreen
    $form.FormBorderStyle = [System.Windows.Forms.FormBorderStyle]::FixedDialog
    $form.MaximizeBox = $false
    $form.MinimizeBox = $false
    $form.TopMost = $true
    $form.BackColor = [System.Drawing.Color]::FromArgb(13, 16, 22)
    $form.ForeColor = [System.Drawing.Color]::FromArgb(230, 236, 245)
    $form.Font = New-Object System.Drawing.Font("Microsoft YaHei UI", 9.5)
    $form.add_FormClosing({
        param($s, $e)
        if (-not $script:closeAllowed) {
            $e.Cancel = $true
        }
    })

    $lblTitle = New-Object System.Windows.Forms.Label
    $lblTitle.Text = "正在更新 Velo ($FromVersion -> $ToVersion)"
    $lblTitle.Location = New-Object System.Drawing.Point(20, 18)
    $lblTitle.Size = New-Object System.Drawing.Size(390, 24)
    $lblTitle.Font = New-Object System.Drawing.Font("Microsoft YaHei UI", 10.5, [System.Drawing.FontStyle]::Bold)
    $lblTitle.ForeColor = [System.Drawing.Color]::FromArgb(230, 236, 245)
    $form.Controls.Add($lblTitle)

    $lblStatus = New-Object System.Windows.Forms.Label
    $lblStatus.Text = "正在准备更新环境..."
    $lblStatus.Location = New-Object System.Drawing.Point(20, 48)
    $lblStatus.Size = New-Object System.Drawing.Size(340, 22)
    $lblStatus.ForeColor = [System.Drawing.Color]::FromArgb(154, 167, 189)
    $form.Controls.Add($lblStatus)

    $lblPct = New-Object System.Windows.Forms.Label
    $lblPct.Text = "0%"
    $lblPct.Location = New-Object System.Drawing.Point(360, 48)
    $lblPct.Size = New-Object System.Drawing.Size(50, 22)
    $lblPct.TextAlign = [System.Drawing.ContentAlignment]::MiddleRight
    $lblPct.ForeColor = [System.Drawing.Color]::FromArgb(96, 165, 250)
    $form.Controls.Add($lblPct)

    $barBg = New-Object System.Windows.Forms.Panel
    $barBg.Location = New-Object System.Drawing.Point(20, 78)
    $barBg.Size = New-Object System.Drawing.Size(390, 10)
    $barBg.BackColor = [System.Drawing.Color]::FromArgb(30, 38, 54)
    $form.Controls.Add($barBg)

    $barFill = New-Object System.Windows.Forms.Panel
    $barFill.Location = New-Object System.Drawing.Point(0, 0)
    $barFill.Size = New-Object System.Drawing.Size(0, 10)
    $barFill.BackColor = [System.Drawing.Color]::FromArgb(59, 130, 246)
    $barBg.Controls.Add($barFill)

    $lblHint = New-Object System.Windows.Forms.Label
    $lblHint.Text = "将自动保留 config.json 与 bin/ 中的 FFmpeg，请勿关闭电源"
    $lblHint.Location = New-Object System.Drawing.Point(20, 100)
    $lblHint.Size = New-Object System.Drawing.Size(390, 20)
    $lblHint.Font = New-Object System.Drawing.Font("Microsoft YaHei UI", 8.5)
    $lblHint.ForeColor = [System.Drawing.Color]::FromArgb(104, 117, 140)
    $form.Controls.Add($lblHint)

    $btnAction = New-Object System.Windows.Forms.Button
    $btnAction.Text = "重新打开旧版本"
    $btnAction.Location = New-Object System.Drawing.Point(210, 122)
    $btnAction.Size = New-Object System.Drawing.Size(116, 28)
    $btnAction.FlatStyle = [System.Windows.Forms.FlatStyle]::Flat
    $btnAction.BackColor = [System.Drawing.Color]::FromArgb(37, 99, 235)
    $btnAction.ForeColor = [System.Drawing.Color]::White
    $btnAction.FlatAppearance.BorderSize = 0
    $btnAction.Visible = $false
    $form.Controls.Add($btnAction)

    $btnClose = New-Object System.Windows.Forms.Button
    $btnClose.Text = "关闭"
    $btnClose.Location = New-Object System.Drawing.Point(334, 122)
    $btnClose.Size = New-Object System.Drawing.Size(76, 28)
    $btnClose.FlatStyle = [System.Windows.Forms.FlatStyle]::Flat
    $btnClose.BackColor = [System.Drawing.Color]::FromArgb(33, 42, 61)
    $btnClose.ForeColor = [System.Drawing.Color]::FromArgb(230, 236, 245)
    $btnClose.FlatAppearance.BorderColor = [System.Drawing.Color]::FromArgb(52, 67, 94)
    $btnClose.Visible = $false
    $btnClose.add_Click({
        $script:closeAllowed = $true
        $form.Close()
    })
    $form.Controls.Add($btnClose)

    $form.Show()
    [System.Windows.Forms.Application]::DoEvents()
    $uiReady = $true
} catch {
    $uiReady = $false
}

function Set-Progress([int]$pct, [string]$msg, [bool]$isError = $false) {
    if (-not $uiReady) { return }
    try {
        $clamped = [Math]::Max(0, [Math]::Min(100, $pct))
        $lblStatus.Text = $msg
        $lblPct.Text = "$clamped%"
        $barFill.Width = [int]([Math]::Round(($barBg.Width * $clamped) / 100.0))
        if ($isError) {
            $barFill.BackColor = [System.Drawing.Color]::FromArgb(239, 68, 68)
            $lblPct.ForeColor = [System.Drawing.Color]::FromArgb(248, 113, 113)
            $lblStatus.ForeColor = [System.Drawing.Color]::FromArgb(252, 165, 165)
        }
        [System.Windows.Forms.Application]::DoEvents()
    } catch {}
}

function Wait-Ui([int]$ms) {
    $deadline = [DateTime]::UtcNow.AddMilliseconds($ms)
    while ([DateTime]::UtcNow -lt $deadline) {
        if ($uiReady) { [System.Windows.Forms.Application]::DoEvents() }
        Start-Sleep -Milliseconds 60
    }
}

function Move-WithRetry([string]$src, [string]$dst, [int]$retries = 10) {
    for ($i = 1; $i -le $retries; $i++) {
        try {
            Move-Item -LiteralPath $src -Destination $dst -Force
            return
        } catch {
            if ($i -eq $retries) { throw }
            Wait-Ui 450
        }
    }
}

$movedOld = New-Object System.Collections.Generic.List[string]
$installedNew = New-Object System.Collections.Generic.List[string]
$targets = @($ExeName, "$ExeName.config", "LICENSE", "_internal")
$exePath = Join-Path $AppDir $ExeName
$errorLogPath = Join-Path $AppDir "_update_error.log"
$successNoticePath = Join-Path $AppDir "_update_success.json"

try {
    # 1. 等待旧主进程彻底退出
    Set-Progress 10 "等待旧版本进程退出..."
    $waitDeadline = [DateTime]::UtcNow.AddSeconds(25)
    while ([DateTime]::UtcNow -lt $waitDeadline) {
        $proc = Get-Process -Id $ParentPid -ErrorAction SilentlyContinue
        if (-not $proc) { break }
        Wait-Ui 200
    }
    $stillRunning = Get-Process -Id $ParentPid -ErrorAction SilentlyContinue
    if ($stillRunning) {
        throw "旧版本进程 (PID $ParentPid) 未能在 25 秒内退出，为安全起见已中止替换。"
    }
    Wait-Ui 650

    # 2. 准备备份目录并移走旧版本核心文件（严禁触碰 config.json 与 bin/）
    Set-Progress 28 "正在备份旧版本程序文件..."
    if (Test-Path -LiteralPath $BackupDir) {
        Remove-Item -LiteralPath $BackupDir -Recurse -Force -ErrorAction SilentlyContinue
    }
    New-Item -ItemType Directory -Path $BackupDir -Force | Out-Null

    $stepIdx = 0
    foreach ($name in $targets) {
        $stepIdx++
        $curItem = Join-Path $AppDir $name
        if (Test-Path -LiteralPath $curItem) {
            Set-Progress (28 + $stepIdx * 6) "正在备份 $name ..."
            $bakItem = Join-Path $BackupDir $name
            Move-WithRetry $curItem $bakItem
            $movedOld.Add($name)
        }
    }

    # 3. 移入新版本文件
    Set-Progress 58 "正在替换新版本程序文件..."
    $stepIdx = 0
    foreach ($name in $targets) {
        $stepIdx++
        $newItem = Join-Path $PayloadDir $name
        $dstItem = Join-Path $AppDir $name
        if (Test-Path -LiteralPath $newItem) {
            Set-Progress (58 + $stepIdx * 7) "正在写入新版 $name ..."
            Move-WithRetry $newItem $dstItem
            $installedNew.Add($name)
        } elseif ($name -eq "$ExeName.config") {
            # 若新包不含 .exe.config，则保留旧版的 MotW 配置
            $bakCfg = Join-Path $BackupDir $name
            if (Test-Path -LiteralPath $bakCfg) {
                Copy-Item -LiteralPath $bakCfg -Destination $dstItem -Force
                $installedNew.Add($name)
            }
        }
    }

    # 若为整包下载且当前尚无 bin/ 目录，才移入 bin/；已有 bin/ 严格保留不覆盖
    $newBin = Join-Path $PayloadDir "bin"
    $curBin = Join-Path $AppDir "bin"
    $binReplaced = $false
    if ((Test-Path -LiteralPath $newBin) -and (-not (Test-Path -LiteralPath $curBin))) {
        Set-Progress 88 "正在初始化 FFmpeg bin 目录..."
        Move-WithRetry $newBin $curBin
        $binReplaced = $true
    }

    # 当保留用户已有 bin/ 目录时，同步保留旧版 _internal/ffmpeg_manifest.json，避免升级主程序后误判原有 FFmpeg
    if (-not $binReplaced) {
        $oldManifest = Join-Path (Join-Path $BackupDir "_internal") "ffmpeg_manifest.json"
        $newManifest = Join-Path (Join-Path $AppDir "_internal") "ffmpeg_manifest.json"
        if (Test-Path -LiteralPath $oldManifest) {
            Copy-Item -LiteralPath $oldManifest -Destination $newManifest -Force -ErrorAction SilentlyContinue
        }
    }

    # 尝试清理新版 DLL 的 Zone.Identifier
    Set-Progress 92 "正在完成安全校验与收尾..."
    $newInternal = Join-Path $AppDir "_internal"
    if (Test-Path -LiteralPath $newInternal) {
        Get-ChildItem -LiteralPath $newInternal -Recurse -Filter "*.dll" -ErrorAction SilentlyContinue | ForEach-Object {
            Unblock-File -LiteralPath $_.FullName -ErrorAction SilentlyContinue
        }
    }

    if (-not (Test-Path -LiteralPath $exePath)) {
        throw "替换完成后未找到新版主程序 $ExeName。"
    }

    # 4. 写入成功标记，启动新版（旧备份交由新版启动后自动清理）
    $noticeObj = @{
        from_version = $FromVersion
        to_version   = $ToVersion
        updated_at   = (Get-Date).ToUniversalTime().ToString("o")
    } | ConvertTo-Json -Compress
    [System.IO.File]::WriteAllText($successNoticePath, $noticeObj, (New-Object System.Text.UTF8Encoding($false)))

    Set-Progress 100 "更新完成，正在启动 $ToVersion ..."
    Wait-Ui 350
    Start-Process -FilePath $exePath -WorkingDirectory $AppDir
    Wait-Ui 300

    if ($uiReady) {
        $script:closeAllowed = $true
        $form.Close()
    }
    exit 0
} catch {
    $errMsg = $_.Exception.Message
    # 自动回滚已替换的新文件并还原旧备份
    Set-Progress 100 "更新失败，正在自动回滚旧版本..." $true
    foreach ($name in $installedNew) {
        $dstItem = Join-Path $AppDir $name
        if (Test-Path -LiteralPath $dstItem) {
            Remove-Item -LiteralPath $dstItem -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
    foreach ($name in $movedOld) {
        $bakItem = Join-Path $BackupDir $name
        $dstItem = Join-Path $AppDir $name
        if (Test-Path -LiteralPath $bakItem) {
            try { Move-WithRetry $bakItem $dstItem 5 } catch {}
        }
    }

    $logText = "更新 $FromVersion -> $ToVersion 失败：$errMsg`r`n已尝试自动回滚至原版本。"
    try {
        [System.IO.File]::WriteAllText($errorLogPath, $logText, (New-Object System.Text.UTF8Encoding($true)))
    } catch {}

    if ($uiReady) {
        Set-Progress 100 "更新失败（已回滚）：$errMsg" $true
        $script:closeAllowed = $true
        $btnAction.Visible = $true
        $btnClose.Visible = $true
        $btnAction.add_Click({
            if (Test-Path -LiteralPath $exePath) {
                Start-Process -FilePath $exePath -WorkingDirectory $AppDir
            }
            $form.Close()
        })
        [System.Windows.Forms.Application]::Run($form)
    } else {
        if (Test-Path -LiteralPath $exePath) {
            Start-Process -FilePath $exePath -WorkingDirectory $AppDir
        }
    }
    exit 1
}
'''


def launch_staged_update(parent_pid: int | None = None) -> dict[str, Any]:
    """在用户手动确认重启后，写出并脱离启动外部 PowerShell 替换脚本（带深色进度窗）。"""
    if not is_frozen_app():
        return {"ok": False, "error": "源码运行模式不支持原地替换重启。"}

    ready = get_ready_update()
    if not ready:
        return {"ok": False, "error": "未找到已准备就绪的更新包，请先重新下载更新。"}

    app_dir = get_app_dir()
    writable, perm_err = _check_dir_writable(app_dir)
    if not writable:
        return {"ok": False, "error": perm_err}

    staging_dir = get_staging_dir()
    backup_dir = get_backup_dir()
    script_path = staging_dir / APPLY_SCRIPT_NAME
    # UTF-8 with BOM，确保 Windows PowerShell 5.1 正确解析中文文案与路径
    script_path.write_text(_APPLY_PS1_TEMPLATE, encoding="utf-8-sig")

    pid = int(parent_pid if parent_pid is not None else os.getpid())
    ps_exe = shutil.which("powershell.exe") or "powershell.exe"
    cmd = [
        ps_exe,
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-WindowStyle",
        "Hidden",
        "-File",
        str(script_path),
        "-AppDir",
        str(app_dir),
        "-PayloadDir",
        str(ready["payload_root"]),
        "-StagingDir",
        str(staging_dir),
        "-BackupDir",
        str(backup_dir),
        "-ParentPid",
        str(pid),
        "-FromVersion",
        APP_TAG,
        "-ToVersion",
        str(ready["target_tag"]),
        "-ExeName",
        f"{APP_NAME}.exe",
    ]

    creationflags = 0
    if os.name == "nt":
        creationflags = (
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        )

    try:
        subprocess.Popen(
            cmd,
            cwd=str(staging_dir),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=creationflags,
        )
    except OSError as exc:
        return {"ok": False, "error": f"启动外部更新脚本失败：{exc}"}

    return {"ok": True, "target_tag": str(ready["target_tag"]), "error": ""}
