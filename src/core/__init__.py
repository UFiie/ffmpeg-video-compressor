# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""核心后端模块公共工具。"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path


def get_project_root() -> Path:
    """返回项目根目录（兼容源码运行与 PyInstaller 打包）。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def resolve_binary(name: str) -> str:
    """优先查找项目 bin/ 目录下的可执行文件，不存在时回退到系统 PATH。"""
    bin_dir = get_project_root() / "bin"
    candidates = [f"{name}.exe", name] if os.name == "nt" else [name, f"{name}.exe"]

    for filename in candidates:
        local_path = bin_dir / filename
        if local_path.is_file():
            return str(local_path)

    system_path = shutil.which(name)
    if system_path:
        return system_path

    raise FileNotFoundError(
        f"未找到 {name}：既不在 {bin_dir} 目录下，也未在系统 PATH 中配置。"
    )


def get_subprocess_kwargs() -> dict:
    """返回跨平台子进程通用参数，Windows 下隐藏控制台窗口。"""
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}
