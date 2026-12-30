# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Windows 绿色便携版一键打包脚本（PyInstaller --onedir --noconsole）。"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
APP_NAME = "VideoCompressor"
APP_VERSION = "v1.9"
DIST_APP_DIR = ROOT / "dist" / APP_NAME

EXE_CONFIG_XML = """<?xml version="1.0" encoding="utf-8"?>
<configuration>
  <runtime>
    <loadFromRemoteSources enabled="true"/>
  </runtime>
</configuration>
"""


def _resolve_ffmpeg_pair() -> tuple[Path | None, Path | None]:
    """优先取项目 bin/ 目录下的 ffmpeg.exe / ffprobe.exe，不存在则从系统 PATH 查找。"""
    resolved: list[Path | None] = []
    for name in ("ffmpeg", "ffprobe"):
        local = ROOT / "bin" / f"{name}.exe"
        if local.is_file():
            resolved.append(local)
            continue
        found = shutil.which(name)
        resolved.append(Path(found) if found else None)
    return resolved[0], resolved[1]


def _copy_ffmpeg_binaries(target_bin_dir: Path) -> None:
    target_bin_dir.mkdir(parents=True, exist_ok=True)
    ffmpeg_src, ffprobe_src = _resolve_ffmpeg_pair()

    for label, src in (("ffmpeg.exe", ffmpeg_src), ("ffprobe.exe", ffprobe_src)):
        if src and src.is_file():
            dst = target_bin_dir / label
            shutil.copy2(src, dst)
            size_mb = dst.stat().st_size / (1024 * 1024)
            print(f"[Bundle] {label:<12} <- {src} ({size_mb:.1f} MB)")
        else:
            print(f"[Warn]   未找到 {label}，请手动将其放入 {target_bin_dir}")


def _create_portable_zip(app_dir: Path, zip_path: Path) -> None:
    if zip_path.exists():
        zip_path.unlink()
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for file_path in app_dir.rglob("*"):
            if file_path.is_file():
                arcname = Path(app_dir.name) / file_path.relative_to(app_dir)
                zf.write(file_path, arcname)
    size_mb = zip_path.stat().st_size / (1024 * 1024)
    print(f"[Zip]    已生成便携压缩包: {zip_path} ({size_mb:.1f} MB)")


def main() -> int:
    parser = argparse.ArgumentParser(description="构建 VideoCompressor Windows 绿色便携版")
    parser.add_argument("--version", type=str, default=APP_VERSION, help=f"发布版本号（默认 {APP_VERSION}）")
    parser.add_argument("--no-bundle-ffmpeg", action="store_true", help="不自动复制 ffmpeg.exe/ffprobe.exe 到发布包 bin/ 目录")
    parser.add_argument("--zip", action="store_true", help="打包完成后同时生成便携版 .zip 压缩包")
    args = parser.parse_args()

    icon_path = ROOT / "src" / "ui" / "app_icon.ico"
    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--onedir",
        "--noconsole",
        "--clean",
        "--noconfirm",
        "--name",
        APP_NAME,
        *(["--icon", str(icon_path)] if icon_path.is_file() else []),
        "--add-data",
        f"{ROOT / 'src' / 'ui'};src/ui",
        "--collect-all",
        "webview",
        "--collect-all",
        "clr_loader",
        "--collect-all",
        "pythonnet",
        "--exclude-module",
        "tkinter",
        "--exclude-module",
        "unittest",
        "--exclude-module",
        "pytest",
        str(ROOT / "src" / "main.py"),
    ]

    print("[Build] 执行 PyInstaller 打包命令:")
    print(" ", subprocess.list2cmdline(cmd))
    proc = subprocess.run(cmd, cwd=str(ROOT))
    if proc.returncode != 0:
        print(f"[Error] PyInstaller 打包失败，退出码: {proc.returncode}")
        return proc.returncode

    if not args.no_bundle_ffmpeg:
        _copy_ffmpeg_binaries(DIST_APP_DIR / "bin")
    else:
        (DIST_APP_DIR / "bin").mkdir(parents=True, exist_ok=True)

    license_src = ROOT / "LICENSE"
    if license_src.is_file():
        shutil.copy2(license_src, DIST_APP_DIR / "LICENSE")
        print(f"[Bundle] {'LICENSE':<12} <- {license_src}")

    # 写出 .exe.config 允许 .NET 加载来自互联网解压的 DLL（防 Windows MotW 锁定报错）
    exe_config_path = DIST_APP_DIR / f"{APP_NAME}.exe.config"
    exe_config_path.write_text(EXE_CONFIG_XML, encoding="utf-8")
    print(f"[Bundle] {exe_config_path.name:<12} -> 允许加载带 MotW 标记的 .NET 程序集")

    # 统计发布目录总大小
    total_bytes = sum(f.stat().st_size for f in DIST_APP_DIR.rglob("*") if f.is_file())
    print(f"\n[Done] 绿色便携版已生成: {DIST_APP_DIR}")
    print(f"       可执行文件: {DIST_APP_DIR / f'{APP_NAME}.exe'}")
    print(f"       目录总大小: {total_bytes / (1024 * 1024):.1f} MB")

    if args.zip:
        ver_tag = args.version.strip()
        zip_name = f"{APP_NAME}-{ver_tag}-win64-portable.zip" if ver_tag else f"{APP_NAME}-win64-portable.zip"
        _create_portable_zip(DIST_APP_DIR, ROOT / "dist" / zip_name)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
