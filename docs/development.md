# 源码开发与打包指南

## 1. 目录结构

```text
Velo/
├── assets/                 # 图标源资产
├── bin/                    # 放置便携版 ffmpeg.exe / ffprobe.exe（为空时回退系统 PATH）
├── docs/
│   ├── screenshot.png      # 软件界面截图
│   ├── guide.md            # 进阶功能与实测参考
│   ├── troubleshooting.md  # 启动诊断、安全校验与常见问题
│   └── development.md      # 本文档
├── src/
│   ├── main.py             # PyWebView 桌面入口、单实例保护、原生拖拽与退出清理
│   ├── version.py          # 单一版本源与仓库常量
│   ├── api/
│   │   ├── bridge.py       # 前后端桥接 API 与后台队列调度引擎
│   │   └── tray.py         # Windows 系统托盘图标与窗口恢复
│   ├── core/
│   │   ├── affinity.py     # CPU 逻辑核心拓扑（P/E 核）与亲和性绑定
│   │   ├── app_updater.py  # 应用内自更新（SHA-256 校验与外部替换脚本）
│   │   ├── config_store.py # 线程安全、原子替换的 config.json 读写
│   │   ├── ffmpeg_health.py# FFmpeg 启动耗时诊断、MotW 检测/解除与完整性校验
│   │   ├── hardware.py     # 异步硬件编码器、零拷贝缩放与 AVX-512 探测缓存
│   │   ├── planner.py      # 目标体积码率反推、智能分辨率与命令拼装
│   │   ├── probe.py        # ffprobe 视频元数据与旋转方向解析
│   │   ├── runner.py       # FFmpeg 子进程管理、进度解析、回退与安全中止
│   │   ├── single_instance.py # Windows 命名互斥体单实例与窗口唤醒
│   │   └── updater.py      # 应用内 FFmpeg 手动检查更新、校验与一键回滚
│   └── ui/                 # 纯 HTML5 / CSS3 / Vanilla JS 双主题界面（零 CDN 依赖）
├── tests/                  # 自动化单元测试与端到端验证脚本
├── build.py                # PyInstaller --onedir --noconsole 绿色便携版打包脚本
├── CHANGELOG.md            # 版本更新日志
├── README.md               # 中文首页
├── README.en.md            # 英文首页
└── requirements.txt
```

## 2. 环境准备与源码运行

- Windows 10 / 11 (x64)
- Python 3.11+
- 系统 `PATH` 已配置 `ffmpeg` / `ffprobe`，或将 `ffmpeg.exe` 与 `ffprobe.exe` 放入项目 `bin/` 目录

```powershell
py -m pip install -r requirements.txt
py -m src.main
```

### 调试开关

- `VC_NATIVE_FRAME=1`：回退使用 Windows 原生窗口边框与标题栏（替代默认无边框顶栏）。

## 3. 自动化测试与端到端自测

```powershell
py -m unittest discover -s tests -v
py tests/test_stage1.py [可选本地视频路径] [--target-mb 10]
```

## 4. 打包 Windows 绿色便携版

```powershell
py -m pip install pyinstaller
py build.py --zip
```

打包完成后会在 `dist/` 生成：

- `dist/Velo/`：绿色便携运行目录（含内置 `_internal/ffmpeg_manifest.json` 出厂校验清单与 `Velo.exe.config`）
- `dist/Velo-<version>-win64-portable.zip` 及 `.sha256`：完整便携包
- `dist/Velo-<version>-win64-app.zip` 及 `.sha256`：不含 `bin/` 的轻量应用更新包
