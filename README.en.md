# Velo (v1.14)

[简体中文](README.md) | **English**

[![License: MITNC-1.1](https://img.shields.io/badge/License-MITNC--1.1-red.svg)](https://github.com/the-shop/mitnc/blob/v1.1/LICENSE)
[![Release](https://img.shields.io/github/v/release/UFiie/Velo?label=Release)](https://github.com/UFiie/Velo/releases)

**Velo** is a lightweight, portable Windows video compression tool powered by **FFmpeg + PyWebView**. It focuses on compressing large videos (screen recordings, raw footage) to a **precise target file size or video bitrate** without manually configuring complex FFmpeg commands.

![Velo Main UI](docs/screenshot.png)

## Key Features

- **Automatic GPU Encoder Detection**: Runs fast asynchronous probe tests at startup to detect **NVIDIA NVENC**, **AMD AMF**, **Intel QSV**, and CPU fallbacks (`libx265` / `libx264`).
- **Zero-Copy Hardware Decode & Scale Pipeline**: Automatically uses hardware scaling and passthrough, respects portrait rotation metadata without upscaling, and falls back to software scaling when needed.
- **Dual-Slider Target Size / Bitrate Control**: Linked 1%–100% percentage sliders calculate exact target video bitrates. Edits apply to the selected video by default, with one-click proportional apply-to-all.
- **Smart Audio Policy & Inflation Guard**: Automatically copies compatible audio streams or transcodes them cleanly; flags outputs larger than the source and offers one-click Recycle Bin cleanup.
- **Adaptive Concurrency & CPU Tuning**: Supports `Auto / 1 / 2 / 3` concurrency with automatic fallback, plus AVX-512 toggle, P/E-core CPU affinity, and 2-pass command editing for software encoding.
- **Liquid Glass Dual-Theme Desktop UX**: Frameless light/dark UI, background encoding in the Windows system tray, single-instance window activation, and collision-safe output naming.
- **Built-in Updaters & Health Diagnostics**: Manual in-app updates for both **Velo** and **FFmpeg** with strict SHA-256 verification, one-click rollback, startup latency diagnostics, and safe MotW unblocking.
- **Collapsible FFmpeg Command Preview**: Inspect, copy, or fine-tune generated FFmpeg commands before execution.

## Quick Start

### End Users (Recommended)

Download the latest portable archive `Velo-*-win64-portable.zip` from [GitHub Releases](https://github.com/UFiie/Velo/releases), extract it, and run `Velo.exe`. You can verify integrity against the accompanying `.sha256` file.

### Run from Source & Build

```powershell
# Install dependencies and launch (requires ffmpeg/ffprobe in PATH or bin/)
py -m pip install -r requirements.txt
py -m src.main

# Build Windows portable folder & release zip archives
py -m pip install pyinstaller
py build.py --zip
```

## Documentation

- [Features & Benchmarks](docs/guide.md) *(中文)* — Hardware pipeline, audio presets, concurrency, updater/rollback, and benchmark results
- [Troubleshooting & Security](docs/troubleshooting.md) *(中文)* — Slow startup diagnostics, SHA-256 verification, MotW handling, and hardware re-probing
- [Development & Packaging Guide](docs/development.md) *(中文)* — Project layout, automated tests, build artifacts, and debug switches
- [Changelog](CHANGELOG.md) — Release history (maintained going forward)

## License

This project's own source code and documentation are licensed under the [**MIT + No Capture License (`MITNC-1.1`)**](LICENSE) (Source-Available, non-OSI; `NC` stands for **No Capture**, not NonCommercial — commercial use is free for non-restricted parties).

> Third-party dependencies and bundled binaries such as `FFmpeg` / `FFprobe` and `pywebview` remain governed by their respective upstream licenses.
