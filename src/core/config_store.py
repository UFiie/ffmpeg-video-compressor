# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""统一 config.json 并发安全读写模块（进程内锁 + 原子替换写入 + 局部段更新 + 损坏恢复）。"""

from __future__ import annotations

import json
import os
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Callable, TypeVar

from . import get_project_root

T = TypeVar("T")

_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: dict[str, threading.RLock] = {}


def get_config_path(config_path: Path | None = None) -> Path:
    """返回 config.json 的规范路径（默认位于项目/便携根目录）。"""
    return Path(config_path) if config_path is not None else get_project_root() / "config.json"


def _get_lock_for_path(path: Path) -> threading.RLock:
    try:
        key = os.path.normcase(str(path.resolve()))
    except OSError:
        key = os.path.normcase(str(path))
    with _LOCKS_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PATH_LOCKS[key] = lock
        return lock


def _backup_corrupt_file(path: Path) -> Path | None:
    """将损坏的 config.json 备份为同级 .corrupt 文件，避免静默覆盖丢失用户数据。"""
    if not path.is_file():
        return None
    stamp = time.strftime("%Y%m%d_%H%M%S")
    backup = path.with_name(f"{path.name}.corrupt.{stamp}")
    try:
        shutil.copy2(path, backup)
        return backup
    except OSError:
        return None


def _read_json_unlocked(path: Path) -> tuple[dict[str, Any], bool]:
    """在已持有路径锁的前提下读取 JSON；返回 (dict, is_corrupt)。"""
    if not path.is_file():
        return {}, False
    try:
        raw = path.read_text(encoding="utf-8-sig")
        if not raw.strip():
            return {}, True
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed, False
        return {}, True
    except (OSError, json.JSONDecodeError, UnicodeError):
        return {}, True


def _write_json_atomic_unlocked(path: Path, data: dict[str, Any]) -> None:
    """在已持有路径锁的前提下执行原子写入（同目录临时文件 + flush/fsync + os.replace）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2, ensure_ascii=False)
    tmp_name = f".{path.name}.{os.getpid()}.{threading.get_ident()}.{time.monotonic_ns()}.tmp"
    tmp_path = path.parent / tmp_name
    try:
        with tmp_path.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def load_config(config_path: Path | None = None) -> dict[str, Any]:
    """线程安全地读取完整配置字典；文件不存在或损坏时安全返回空字典。"""
    path = get_config_path(config_path)
    lock = _get_lock_for_path(path)
    with lock:
        data, _ = _read_json_unlocked(path)
        return data


def save_config(data: dict[str, Any], config_path: Path | None = None) -> None:
    """线程安全且原子地写入完整配置字典。"""
    path = get_config_path(config_path)
    lock = _get_lock_for_path(path)
    with lock:
        _write_json_atomic_unlocked(path, data)


def update_config(
    mutator: Callable[[dict[str, Any]], T],
    config_path: Path | None = None,
    *,
    backup_if_corrupt: bool = True,
) -> T:
    """在路径锁内执行 read -> mutate -> atomic write，防止后台任务与用户设置相互覆盖。"""
    path = get_config_path(config_path)
    lock = _get_lock_for_path(path)
    with lock:
        data, is_corrupt = _read_json_unlocked(path)
        if is_corrupt and backup_if_corrupt:
            _backup_corrupt_file(path)
        result = mutator(data)
        _write_json_atomic_unlocked(path, data)
        return result


def update_config_section(
    section_key: str,
    mutator: Callable[[dict[str, Any]], T],
    config_path: Path | None = None,
    *,
    backup_if_corrupt: bool = True,
) -> T:
    """仅更新 config.json 中指定顶层字典段（如 preferences / hosts / ffmpeg_version_cache），不影响其他段。"""

    def _apply(root: dict[str, Any]) -> T:
        sec = root.get(section_key)
        if not isinstance(sec, dict):
            sec = {}
            root[section_key] = sec
        return mutator(sec)

    return update_config(_apply, config_path=config_path, backup_if_corrupt=backup_if_corrupt)
