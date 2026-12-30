# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""应用内 FFmpeg 手动检查更新、SHA-256 校验安装与一键回滚模块（零第三方依赖）。"""

from __future__ import annotations

import hashlib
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
from pathlib import Path
from typing import Any, Callable

from ..version import APP_NAME, APP_VERSION
from . import get_project_root, get_subprocess_kwargs, resolve_binary

RELEASE_VERSION_URL = "https://www.gyan.dev/ffmpeg/builds/release-version"
RELEASE_ZIP_URL = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"
RELEASE_SHA256_URL = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip.sha256"
DOWNLOAD_PAGE_URL = "https://www.gyan.dev/ffmpeg/builds/"

USER_AGENT = f"{APP_NAME}/{APP_VERSION} (Windows; FFmpeg Updater)"
CHUNK_SIZE = 64 * 1024

UpdateProgressCallback = Callable[[dict[str, Any]], None]


def get_bin_dir() -> Path:
    return get_project_root() / "bin"


def get_backup_dir() -> Path:
    return get_bin_dir() / "backup"


def _probe_binary_version(binary_path: str | Path, timeout_sec: float = 6.0) -> tuple[bool, str, str]:
    """执行 `<bin> -version`，返回 (可执行, 主版本号, 原始首行)。"""
    p = Path(binary_path)
    if not p.is_file():
        return False, "", ""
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
        if proc.returncode != 0:
            return False, "", ""
        first_line = (proc.stdout or "").splitlines()[0].strip() if proc.stdout else ""
        # 典型输出: "ffmpeg version 8.1.1-essentials_build-www.gyan.dev Copyright ..."
        m = re.search(r"version\s+([^\s]+)", first_line, re.IGNORECASE)
        raw_ver = m.group(1) if m else ""
        short_m = re.match(r"(\d+(?:\.\d+)+)", raw_ver)
        short_ver = short_m.group(1) if short_m else raw_ver
        return bool(short_ver), short_ver, raw_ver
    except (OSError, subprocess.TimeoutExpired, IndexError):
        return False, "", ""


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


def get_ffmpeg_info() -> dict[str, Any]:
    """读取本机当前 FFmpeg 版本、来源（bin/ 或 PATH）及备份状态（纯本地，不联网）。"""
    bin_dir = get_bin_dir()
    backup_dir = get_backup_dir()

    try:
        ffmpeg_path = resolve_binary("ffmpeg")
    except FileNotFoundError:
        ffmpeg_path = ""

    ok, version, raw_version = _probe_binary_version(ffmpeg_path) if ffmpeg_path else (False, "", "")

    is_bundled = False
    if ffmpeg_path:
        try:
            is_bundled = Path(ffmpeg_path).resolve().parent == bin_dir.resolve()
        except OSError:
            is_bundled = False

    backup_ffmpeg = backup_dir / "ffmpeg.exe"
    backup_ffprobe = backup_dir / "ffprobe.exe"
    has_backup = backup_ffmpeg.is_file() and backup_ffprobe.is_file()
    backup_version = ""
    if has_backup:
        _, backup_version, _ = _probe_binary_version(backup_ffmpeg)

    return {
        "available": ok,
        "version": version or "未知",
        "raw_version": raw_version,
        "ffmpeg_path": ffmpeg_path,
        "is_bundled": is_bundled,
        "bin_dir": str(bin_dir),
        "has_backup": has_backup,
        "backup_version": backup_version,
        "download_page_url": DOWNLOAD_PAGE_URL,
    }


def _http_get_text(url: str, timeout_sec: float = 10.0) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        return resp.read().decode("utf-8", errors="replace").strip()


def check_ffmpeg_update(timeout_sec: float = 10.0) -> dict[str, Any]:
    """手动联网查询 gyan.dev 最新 FFmpeg 正式版版本号。"""
    info = get_ffmpeg_info()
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

                # 5. 在临时目录预跑 -version 验证可执行
                emit("verifying_bin", 90.0, "正在预检新版可执行文件...")
                ok_ff, new_ver, _ = _probe_binary_version(extracted["ffmpeg.exe"])
                ok_fp, _, _ = _probe_binary_version(extracted["ffprobe.exe"])
                if not ok_ff or not ok_fp:
                    return {
                        "ok": False,
                        "cancelled": False,
                        "error": "新版 FFmpeg 预检失败（无法正常执行 -version），已放弃替换。",
                    }

                # 6. 备份旧版到 bin/backup/ 并替换
                emit("installing", 95.0, f"正在备份旧版并安装 FFmpeg {new_ver}...")
                cur_ff = bin_dir / "ffmpeg.exe"
                cur_fp = bin_dir / "ffprobe.exe"
                backed_up = False
                if cur_ff.is_file() and cur_fp.is_file():
                    backup_dir.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(cur_ff, backup_dir / "ffmpeg.exe")
                    shutil.copy2(cur_fp, backup_dir / "ffprobe.exe")
                    backed_up = True

                try:
                    shutil.copy2(extracted["ffmpeg.exe"], cur_ff)
                    shutil.copy2(extracted["ffprobe.exe"], cur_fp)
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
                        "error": f"替换 bin/ 文件失败（文件可能被占用）: {exc}",
                    }

                emit("redetecting", 98.0, "安装完成，正在重新检测硬件编码能力...")
                return {
                    "ok": True,
                    "cancelled": False,
                    "new_version": new_ver,
                    "backed_up": backed_up,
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
        """从 bin/backup/ 秒级还原上一版本 FFmpeg。"""
        bin_dir = get_bin_dir()
        backup_dir = get_backup_dir()
        bk_ff = backup_dir / "ffmpeg.exe"
        bk_fp = backup_dir / "ffprobe.exe"

        if not (bk_ff.is_file() and bk_fp.is_file()):
            return {"ok": False, "error": "未找到可回滚的备份文件（bin/backup/ 为空）。"}

        writable, perm_err = _check_dir_writable(bin_dir)
        if not writable:
            return {"ok": False, "error": perm_err}

        ok_ff, restored_ver, _ = _probe_binary_version(bk_ff)
        ok_fp, _, _ = _probe_binary_version(bk_fp)
        if not ok_ff or not ok_fp:
            return {"ok": False, "error": "备份文件校验失败，无法回滚。"}

        try:
            shutil.copy2(bk_ff, bin_dir / "ffmpeg.exe")
            shutil.copy2(bk_fp, bin_dir / "ffprobe.exe")
            # 还原后清理旧备份，避免界面反复提示回滚到相同版本
            bk_ff.unlink(missing_ok=True)
            bk_fp.unlink(missing_ok=True)
            try:
                backup_dir.rmdir()
            except OSError:
                pass
            return {"ok": True, "restored_version": restored_ver, "error": ""}
        except OSError as exc:
            return {"ok": False, "error": f"回滚替换失败（文件可能被占用）: {exc}"}
