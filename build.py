# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Windows 绿色便携版一键打包脚本（PyInstaller --onedir --noconsole）。"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.version import APP_NAME, APP_TAG as APP_VERSION

DIST_APP_DIR = ROOT / "dist" / APP_NAME

ZIP_EXCLUDED_TOP_NAMES = {
    "config.json",
    "_update_staging",
    "_update_backup",
    "_update_success.json",
    "_update_error.log",
}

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


def _compute_file_sha256(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest().lower()


def _strip_motw_file(path: Path) -> None:
    if os.name != "nt":
        return
    stream = f"{path}:Zone.Identifier"
    try:
        if os.path.exists(stream):
            os.remove(stream)
    except OSError:
        pass


def _probe_version_short(binary_path: Path) -> str:
    try:
        proc = subprocess.run(
            [str(binary_path), "-version"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10.0,
        )
        if proc.returncode != 0 or not proc.stdout:
            return ""
        first_line = proc.stdout.splitlines()[0].strip()
        m = re.search(r"version\s+([^\s]+)", first_line, re.IGNORECASE)
        raw_ver = m.group(1) if m else ""
        short_m = re.match(r"(\d+(?:\.\d+)+)", raw_ver)
        return short_m.group(1) if short_m else raw_ver
    except Exception:
        return ""


def _write_ffmpeg_manifest(app_dir: Path, app_version: str) -> Path | None:
    """为正式发布包内随附的 bin/ffmpeg.exe 与 bin/ffprobe.exe 生成只读出厂 SHA-256 清单。"""
    bin_dir = app_dir / "bin"
    ff_path = bin_dir / "ffmpeg.exe"
    fp_path = bin_dir / "ffprobe.exe"
    if not (ff_path.is_file() and fp_path.is_file()):
        print("[Warn]   bin/ 中缺少完整的 ffmpeg.exe / ffprobe.exe，跳过生成 ffmpeg_manifest.json")
        return None

    files_section: dict[str, dict[str, object]] = {}
    for fname, fpath in (("ffmpeg.exe", ff_path), ("ffprobe.exe", fp_path)):
        _strip_motw_file(fpath)
        sha = _compute_file_sha256(fpath)
        size = int(fpath.stat().st_size)
        ver = _probe_version_short(fpath)
        files_section[fname] = {
            "filename": fname,
            "size": size,
            "sha256": sha,
            "version": ver,
        }
        print(f"[Hash]   {fname:<12} ver={ver or '未知'} sha256={sha[:16]}...")

    manifest = {
        "schema_version": 1,
        "app_version": app_version,
        "source": "official_portable",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "files": files_section,
    }
    internal_dir = app_dir / "_internal"
    internal_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = internal_dir / "ffmpeg_manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"[Bundle] {manifest_path.name:<12} -> {manifest_path}")
    return manifest_path


def _write_zip_sha256_sidecar(zip_path: Path) -> Path:
    """为生成的发布压缩包写出标准 `<sha256>  <filename>` 伴随校验文件。"""
    sha = _compute_file_sha256(zip_path)
    sidecar = zip_path.with_name(f"{zip_path.name}.sha256")
    sidecar.write_text(f"{sha}  {zip_path.name}\n", encoding="utf-8")
    print(f"[SHA256] {sidecar.name} -> {sha}")
    return sidecar


def _copy_ffmpeg_binaries(target_bin_dir: Path) -> None:
    target_bin_dir.mkdir(parents=True, exist_ok=True)
    ffmpeg_src, ffprobe_src = _resolve_ffmpeg_pair()

    for label, src in (("ffmpeg.exe", ffmpeg_src), ("ffprobe.exe", ffprobe_src)):
        if src and src.is_file():
            dst = target_bin_dir / label
            shutil.copy2(src, dst)
            _strip_motw_file(dst)
            size_mb = dst.stat().st_size / (1024 * 1024)
            print(f"[Bundle] {label:<12} <- {src} ({size_mb:.1f} MB)")
        else:
            print(f"[Warn]   未找到 {label}，请手动将其放入 {target_bin_dir}")


def _create_portable_zip(app_dir: Path, zip_path: Path, exclude_bin: bool = False) -> None:
    if zip_path.exists():
        zip_path.unlink()
    excluded = set(ZIP_EXCLUDED_TOP_NAMES)
    if exclude_bin:
        excluded.add("bin")
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for file_path in app_dir.rglob("*"):
            if not file_path.is_file():
                continue
            rel = file_path.relative_to(app_dir)
            if rel.parts and rel.parts[0] in excluded:
                continue
            # 轻量更新包不含 bin/，亦不携带出厂 ffmpeg_manifest.json，防止覆盖用户已有便携包清单
            if exclude_bin and rel.as_posix().lower() == "_internal/ffmpeg_manifest.json":
                continue
            if file_path.suffix.lower() in (".exe", ".dll"):
                _strip_motw_file(file_path)
            arcname = Path(app_dir.name) / rel
            zf.write(file_path, arcname)
    size_mb = zip_path.stat().st_size / (1024 * 1024)
    label = "轻量更新包" if exclude_bin else "便携压缩包"
    print(f"[Zip]    已生成{label}: {zip_path} ({size_mb:.1f} MB)")
    _write_zip_sha256_sidecar(zip_path)


def main() -> int:
    parser = argparse.ArgumentParser(description="构建 VideoCompressor Windows 绿色便携版")
    parser.add_argument("--version", type=str, default=APP_VERSION, help=f"发布版本号（默认 {APP_VERSION}）")
    parser.add_argument("--no-bundle-ffmpeg", action="store_true", help="不自动复制 ffmpeg.exe/ffprobe.exe 到发布包 bin/ 目录")
    parser.add_argument("--zip", action="store_true", help="打包完成后生成完整便携版 .zip 及不含 bin/ 的轻量更新包 -app.zip")
    parser.add_argument("--app-zip", action="store_true", help="仅生成不含 bin/ 的轻量应用更新包 (-app.zip)")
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
        _write_ffmpeg_manifest(DIST_APP_DIR, args.version.strip() or APP_VERSION)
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

    ver_tag = args.version.strip()
    if args.zip:
        zip_name = f"{APP_NAME}-{ver_tag}-win64-portable.zip" if ver_tag else f"{APP_NAME}-win64-portable.zip"
        _create_portable_zip(DIST_APP_DIR, ROOT / "dist" / zip_name, exclude_bin=False)

    if args.zip or args.app_zip:
        app_zip_name = f"{APP_NAME}-{ver_tag}-win64-app.zip" if ver_tag else f"{APP_NAME}-win64-app.zip"
        _create_portable_zip(DIST_APP_DIR, ROOT / "dist" / app_zip_name, exclude_bin=True)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
