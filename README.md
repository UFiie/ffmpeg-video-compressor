# Velo (v1.14)

**简体中文** | [English](README.en.md)

[![License: MITNC-1.1](https://img.shields.io/badge/License-MITNC--1.1-red.svg)](https://github.com/the-shop/mitnc/blob/v1.1/LICENSE)
[![Release](https://img.shields.io/github/v/release/UFiie/Velo?label=Release)](https://github.com/UFiie/Velo/releases)

**Velo** 是一款面向 Windows 的**绿色便携硬件加速视频精准压制工具**，基于 **FFmpeg + PyWebView** 构建，专注解决大体积视频（如录屏、素材）**按目标体积或码率精准压制**的痛点。

![Velo 主界面](docs/screenshot.png)

## 核心特性

- **多品牌 GPU 硬件编码自动适配**：启动时后台异步并发实测可用编码器，自动识别 **NVIDIA NVENC**、**AMD AMF**、**Intel QSV** 及 CPU 兜底（`libx265` / `libx264`）。
- **全硬件零拷贝缩放与直通管线**：自动匹配硬件解码与缩放滤镜，兼容竖屏旋转元数据与“只降不升”规则，异常片源自动回退软缩重试。
- **目标体积 / 码率双滑条精准压制**：1%～100% 双向反算视频码率，默认作用于当前选中视频，支持一键按比例应用到整个队列。
- **智能音频策略与膨胀防护**：按音轨码率自动决定无损复制或转码，压制后若体积大于原视频自动预警并支持一键移入回收站。
- **自适应多任务并发与 CPU 精细控制**：支持 `自动 / 1 / 2 / 3` 并发模式与异常自动降级；软编支持 AVX-512 开关、P/E 核亲和性及 2-pass 微调。
- **Liquid Glass 双主题与桌面体验**：提供冰蓝浅色 / 深色磨砂无边框界面、系统托盘后台压制、单实例互斥唤醒与智能防覆盖文件命名。
- **内建自更新与健康诊断**：支持手动检查更新 **Velo** 与 **FFmpeg**（严格 SHA-256 校验、一键回滚），提供启动耗时诊断与 MotW 标记安全解除。
- **可折叠命令预览**：实时展示 FFmpeg 命令行，支持一键复制与手动微调后直接执行。

## 快速开始

### 普通用户（推荐）

前往 [GitHub Releases](https://github.com/UFiie/Velo/releases) 下载最新便携压缩包 `Velo-*-win64-portable.zip`，解压后直接运行 `Velo.exe`（可对照同名 `.sha256` 文件核验完整性）。

### 源码运行与打包

```powershell
# 安装依赖并启动（需系统 PATH 已有 ffmpeg/ffprobe 或放入 bin/）
py -m pip install -r requirements.txt
py -m src.main

# 打包绿色便携版与更新包
py -m pip install pyinstaller
py build.py --zip
```

## 文档

- [进阶功能与实测参考](docs/guide.md) — 硬件管线、音频策略、并发控制、更新回滚与性能基准
- [启动诊断与常见问题](docs/troubleshooting.md) — 启动缓慢排查、SHA-256 校验、MotW 解除与硬件重测
- [源码开发与打包指南](docs/development.md) — 最新目录结构、自动化测试、构建产物与调试开关
- [更新日志](CHANGELOG.md) — 版本变更记录（后续持续维护）

## 开源协议 (License)

本项目自有源代码与文档采用 [**MIT + No Capture License (`MITNC-1.1`)**](LICENSE)（Source-Available，非 OSI 开源协议；其中的 `NC` 代表 **No Capture** 而非 NonCommercial，商业使用对非受限方完全免费）。

> 第三方依赖与便携发布包中随附的 `FFmpeg` / `FFprobe` 二进制文件及 `pywebview` 等开源组件，仍各自遵循其原始上游协议。
