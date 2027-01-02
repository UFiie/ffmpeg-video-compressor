# Velo (v1.13)

[![License: MITNC-1.1](https://img.shields.io/badge/License-MITNC--1.1-red.svg)](https://github.com/the-shop/mitnc/blob/v1.1/LICENSE)

> **Velo** is a lightweight, portable Windows video compression tool powered by FFmpeg.
>
> Precisely compress videos by target file size or video bitrate with automatic GPU hardware encoding (NVIDIA NVENC, AMD AMF, Intel QSV), zero-copy hardware scaling, batch processing, and intelligent audio handling.
>
> Designed for users who want smaller video files without manually configuring complex FFmpeg commands.

**Velo** 是一款面向 Windows 的**绿色便携硬件加速视频精准压制工具**，基于 **FFmpeg + PyWebView** 构建，专注解决大体积视频（如 1 小时 10GB+ 录屏/素材）**按目标体积或码率精准压制**的痛点。

![Velo v1.13 主界面](docs/screenshot.png)

## 核心特性

- **多品牌硬件编码自动适配（0.1s 并发自检）**
  - 不依赖注册表/WMI 猜显卡型号，直接并发执行 0.1 秒虚拟帧实测，自动识别本机可用的 **NVIDIA NVENC**、**AMD AMF**、**Intel QSV** 及 CPU 兜底编码器（`libx265` / `libx264`）。
  - 同时实测各阵营硬件缩放滤镜（`scale_cuda` / `scale_qsv` / `vpp_qsv` / `vpp_amf`）以及 **AV1 B 帧能力**（`av1_amf` 的 `-max_b_frames 3 -bf 2`、`av1_nvenc` 的 `-bf 3`，v1.6 新增），仅在确认支持的架构上自动注入，不支持的设备（如 RDNA 3 核显）自动省略防报错；全部能力按主机名（`hostname`）缓存至同级 `config.json`。
- **精准控体积码率反推**
  - 根据视频时长、目标体积与音轨码率自动反推视频目标码率，实测体积误差稳定在 **+0% ~ -6%** 区间。
  - **智能音频策略**：原音轨为 AAC / Opus 且码率 ≤ 256 kbps 时直接无损 `-c:a copy`，否则自动转码 AAC 192k；支持手动选择无损复制、`AAC 192k`、`AAC 128k` 及面向会议/课程录屏的 **`AAC 64k（语音/录屏，单声道）`**（v1.8 新增）。
  - 内置低码率预警（`< 500 kbps`）、目标体积校验，以及画质优先模式下的**低码率片源/近无损档位事前膨胀预警**与音频升码率提示（v1.8 新增）。
- **全硬件解码 + 缩放 / 直通零拷贝管线（v1.3 升级）**
  - 支持 `NVENC (cuda + scale_cuda)`、`QSV (qsv + scale_qsv / vpp_qsv)`、`AMF (amf / d3d11va + vpp_amf)` 全硬件零拷贝链路，无论是否缩放分辨率均默认走全硬件解码零拷贝直通，显著降低 CPU 占用并进一步提速。
  - **智能竖屏兼容 & 只降不升**：结合 `rotation` 旋转元数据按短边计算精确偶数分辨率（如竖屏 `2160×3840` 限 1080p 自动输出 `1080×1920`）；原视频短边已小于等于目标值时自动跳过缩放。
  - **异常片源无缝回退**：遇到冷门编码或 10-bit 4:2:2 等硬件管线不支持的片源时，自动无缝回退为软件缩放（Lanczos）+ 硬件编码重试。
- **Liquid Glass 磨砂玻璃双主题桌面交互、无边框一体化顶栏与引擎自管理（v1.10 / v1.11 / v1.12 / v1.13 升级）**
  - **「体积 / 码率」双滑条联动与单视频作用域重构（v1.13 新增）**：升级为期望输出体积与期望输出码率双滑条（1%～100% 高精度双向反算，支持点击百分比及数值精确输入）；默认未设置空态，右侧参数修改默认仅作用于当前选中视频，点击右上角「应用到全部」后按各视频原始体积/码率同比例应用；左侧队列按需展示每个已设置视频的「压缩设置」摘要，未设置视频在开始压缩前自动拦截提醒。
  - **系统托盘后台压制、关闭行为记忆与压缩率展示优化（v1.12 新增）**：支持 Windows 通知区域系统托盘（最小化到托盘后后台继续压制、单击图标恢复窗口、托盘右键支持打开主窗口与退出软件）；关闭确认弹窗新增「记住本次选择，以后不再提示」复选框（压制中退出仍保留风险预警防止误杀），并在「偏好设置」气泡中提供 `每次询问 / 最小化到托盘 / 退出软件` 三档切换；增加退出状态保护以防止退出过程中遗漏或新起 FFmpeg 子进程；左侧已完成任务卡片的压制后百分比统一改为对比原始体积（`节省 XX.X%` / `比原文件大 +X.X%`）。
  - **后台异步自检、版本/AVX-512 缓存与引擎健康诊断（v1.11 新增）**：将首次硬件自检移至后台异步执行并加入 SetupAPI 物理显卡厂商预过滤与统一原子配置存储；缓存 FFmpeg/FFprobe/备份版本及 AVX-512 实测结果实现二次启动零 FFmpeg 子进程；在 FFmpeg 引擎管理弹窗内新增按需 SHA-256 完整性校验、启动耗时诊断（区分终端防护目录扫描与 MotW）与单次显式解除标记；主程序自更新启用严格 SHA-256 校验，打包脚本自动产出出厂校验清单与 `.sha256` 文件。
  - **全新 Liquid Glass 视觉重构与无边框一体化顶栏（v1.10 升级）**：升级为冰蓝浅色（默认）/ 深色磨砂双主题界面，支持一键切换并持久化；将系统原生标题栏升级为 54px 无边框一体化顶栏，支持顶栏原生拖拽、双击最大化/还原（不遮挡 Windows 任务栏）、8 方向边缘缩放与 Win11 原生圆角（保留 `VC_NATIVE_FRAME=1` 回退开关）。
  - **输出文件智能命名与防覆盖保护（v1.10 新增）**：导出文件名自动采用 `源文件名_编码方式_YYYYMMDD_HHMM`（如 `video_hevc_20261231_1107.mp4`），同分钟内重名或并发冲突时自动递增 `(1)`、`(2)`，不再静默覆盖历史导出文件。
  - **应用内自更新与轻量更新包支持（v1.10 新增）**：点击顶栏 `ⓘ` 信息气泡中的版本号可检测 GitHub Releases 新版本，支持优先下载不含 `bin/` 的轻量 `-app.zip` 更新包、SHA-256 校验及手动确认重启替换，完整保留本地 `config.json` 与 `FFmpeg`。
  - **全新应用图标与顶部 GitHub 快捷入口（v1.9 新增）**：采用全新透明底多尺寸图标（覆盖 `.exe` / 任务栏 / 窗口标题栏 / 界面 Logo）；移除底部 GitHub 链接整行，在左上角版本号右侧新增与界面配色统一的 GitHub 描边按钮，点击直接用浏览器打开仓库首页。
  - **目标体积模式「压制速度 / 画质精细度」滑块优化（v1.9 升级）**：将容易误解的五档下拉框改为五档滑块条，文案调整为直观的「极速 · 画质较糙 / 偏快 · 略降画质 / 均衡 · 推荐 / 精细 · 耗时较长 / 极致 · 耗时最长」，并实时提示对画质与耗时的影响。
  - **CPU 2-pass 与自定义命令增强（v1.9 修复/升级）**：支持自定义微调 2-pass 两行 FFmpeg 命令并同步预览双行命令；修复 `-x264-params` / `-x265-params` 参数分隔符为冒号 `:`；优化 2-pass 第一遍进度 ETA 显示与子进程管道关闭清理。
  - **压制体积膨胀防护与一键清理（v1.8 新增）**：压制进行中实时比对已生成体积并高亮超原体积状态；完成后若输出反而大于原视频，自动弹出警告、高亮膨胀比例，并支持经轻量确认一键将膨胀输出文件移入 Windows 回收站（严格保护原视频）。
  - **CPU 软编精细化控制（AVX-512 & CPU 亲和性）**：使用 CPU 软件编码时支持 AVX-512 指令集开关、逻辑 CPU 亲和性绑定（支持混合架构 P/E 核一键选择与 `libx265` 掩码持续约束），并修复 AVX-512 复选框默认状态判断。
  - **应用内 FFmpeg 手动检查更新与一键回滚（v1.7 新增）**：启动不自动联网；点击顶部 FFmpeg 版本徽章可手动查询 gyan.dev 最新正式版，流式下载并校验 SHA-256 与 `-version` 预检后安全替换，自动备份旧版至 `bin/backup/` 并重测硬件，兼容异常可一键秒级回滚。
  - **Windows MotW 锁定双保险修复（v1.7 新增）**：便携包内置 `Velo.exe.config`（`loadFromRemoteSources`）+ 启动前静默清理 `_internal` 下 `.dll` 的 `Zone.Identifier` 标记，彻底解决浏览器下载解压后 `.NET` 拒绝加载 `Python.Runtime.dll` 的问题。
  - 支持全窗口原生拖拽导入（直接读取 `pywebviewFullPath`，不触发浏览器内存复制）与多文件批量队列；支持 **「应用到全部 / 仅当前视频」** 全局默认 + 单任务独立参数覆盖（编码器全队共用）。
  - **自适应 / 可选多任务并发（v1.6 新增）**：队列工具栏支持 `自动 / 1 / 2 / 3` 并发模式切换（默认 `自动`：全硬件管线保持 1 路避免争抢编码引擎，高核数 CPU 处理 1080p 软缩/软编时自动提升至 2 路）；并发启动初期若遇显存/会话上限异常退出，自动降级为单任务顺序压制并重新排队；支持单任务精准取消且互不干扰。
  - 一体化「压制前后对照设置表」实时预览原视频与预计压制后参数，支持 `.mp4` / `.mkv` 输出封装与 `2160p / 1440p / 1080p / 720p`、`60 / 30 / 24 fps` 快捷档位。
  - 实时展示进度条、编码倍速、ETA 预计剩余时间与已生成体积；支持单任务取消、全部中止及关闭窗口自动清理子进程，杜绝残留 `ffmpeg.exe`。
  - 底部提供可折叠 FFmpeg 命令行实时预览，支持一键复制与开启「手动微调命令」后直接执行。

## 实测参考数据（Intel Core 5 220H / Xe-LP）

| 测试场景 | 管线模式 | 输出分辨率 | 目标 / 实际体积 | 编码倍速 |
| --- | --- | --- | --- | --- |
| 1080p 常规压制（15s） | `hevc_qsv` 目标体积模式 | `1920×1080` | 10.00 MB / 9.88 MB (**-1.20%**) | **2.85x** |
| 4K → 1080p 缩放压制（5s） | 全硬件零拷贝 (`scale_qsv`) | `1920×1080` | 4.00 MB / 3.88 MB (**-3.00%**) | **2.03x** (+41% vs 软缩 1.44x) |
| 竖屏 4K → 1080p（5s） | 全硬件零拷贝 (`scale_qsv`) | `1080×1920` | 4.00 MB / 3.91 MB | **1.95x** |

## 目录结构

```text
Velo/
├── bin/                    # 放置便携版 ffmpeg.exe / ffprobe.exe（为空时自动回退系统 PATH）
├── docs/
│   └── screenshot.png      # 软件界面截图
├── src/
│   ├── main.py             # PyWebView 桌面入口、原生文件拖放与退出清理
│   ├── api/
│   │   └── bridge.py       # 前后端桥接 API 与后台队列调度引擎
│   ├── core/
│   │   ├── hardware.py     # 并发硬件编码器 & 硬件缩放探测与按主机名缓存
│   │   ├── probe.py        # ffprobe 视频元数据与旋转方向解析
│   │   ├── planner.py      # 目标体积码率反推、智能分辨率计算与全硬件管线拼装
│   │   ├── runner.py       # FFmpeg 子进程管理、进度流解析、失败回退与安全中止
│   │   └── updater.py      # 应用内 FFmpeg 手动检查更新、SHA-256 校验与一键回滚
│   └── ui/                 # 纯 HTML5 / CSS3 / Vanilla JS 暗色极简前端（零 CDN 依赖）
├── build.py                # PyInstaller --onedir --noconsole 绿色便携版一键打包脚本
├── tests/                  # 自动化单元测试与命令行端到端验证脚本
└── requirements.txt
```

## 快速开始

### 1. 环境准备（源码运行）
- Windows 10 / 11 (x64)
- Python 3.11+
- 系统 PATH 已配置 `ffmpeg` / `ffprobe`，或将 `ffmpeg.exe` 与 `ffprobe.exe` 放入项目 `bin/` 目录

```powershell
py -m pip install -r requirements.txt
py -m src.main
```

### 2. 自动化测试与命令行端到端自测
```powershell
py -m unittest discover -s tests -v
py tests/test_stage1.py [可选本地视频路径] [--target-mb 10]
```

### 3. 打包 Windows 绿色便携版
```powershell
py -m pip install pyinstaller
py build.py --zip
```
打包完成后会在 `dist/Velo/` 生成绿色便携目录（含内置 `_internal/ffmpeg_manifest.json` 出厂校验清单），并在 `dist/` 生成完整便携包 `Velo-v1.13-win64-portable.zip`、轻量更新包 `Velo-v1.13-win64-app.zip` 及对应的 `.sha256` 校验文件。

## Windows 启动缓慢或硬件自检耗时过长

### 1. 部分设备首次启动缓慢的常见原因
在绝大多数家用 Windows 电脑上，本程序首次硬件自检耗时约 1–2 秒，二次启动命中缓存可在 1 秒内就绪。但在部分办公/企业电脑上，可能出现硬件自检耗时 10–20 秒或导入视频变慢的情况，通常由以下原因叠加引起：

- **安全软件 / 企业终端防护按目录实时扫描（最常见主因）**：由于绿色便携版与随附的 `ffmpeg.exe` / `ffprobe.exe`（单个体积超过 100 MB）未购买商业代码签名证书，部分企业终端防护软件（如奇安信天擎等主动防御）会在每次启动未签名 EXE 时对非排除目录执行实时信誉扫描，单次 `ffmpeg -version` 即可耗费 3–4 秒。
- **Windows 互联网下载标记（MotW / `Zone.Identifier`）与首次冷加载**：通过浏览器下载并由资源管理器解压的便携包，文件会携带 Windows 互联网来源标记（Mark of the Web）。在部分环境下可能增加首次加载检查开销。
- **存储介质速度差异**：直接从机械硬盘或慢速 U 盘运行大体积静态编译版 FFmpeg 时，冷加载时间明显长于本地 SSD。

> 从本版本起，主程序已将首次硬件自检移至后台异步执行，主界面可立即打开交互；同时加入物理显卡厂商预过滤、FFmpeg/FFprobe/备份版本缓存及 AVX-512 缓存，二次启动不再重复拉起 FFmpeg 子进程。

### 2. 如何使用软件内启动诊断与完整性校验
1. 点击顶栏 `ⓘ` 图标 → **FFmpeg 内核**右侧按钮打开 **FFmpeg 引擎管理** 弹窗。
2. 点击 **「启动诊断」**：实测 `ffmpeg` 冷/热启动及 `ffprobe` 响应耗时，并自动检测 `bin/` 目录是否存在 MotW 标记与潜在性能瓶颈：
   - `≤ 500 ms`：正常
   - `500–1500 ms`：较慢（建议移至本地 SSD 工作目录）
   - `> 1500 ms`：异常偏慢（高度指向安全软件按目录实时扫描）
3. 点击 **「完整性校验」**：按需对 `bin/ffmpeg.exe` 与 `bin/ffprobe.exe` 执行独立流式 SHA-256 校验，比对随包只读出厂清单或本机应用内更新受信任记录。

### 3. 如何确认官方来源与核验发布包 SHA-256
- 请仅从官方仓库 [GitHub Releases](https://github.com/UFiie/Velo/releases) 下载便携压缩包与对应的 `.sha256` 伴随文件。
- 可在 PowerShell 中手动核验下载包 SHA-256：
  ```powershell
  Get-FileHash .\Velo-v1.13-win64-portable.zip -Algorithm SHA256
  ```
  将输出的哈希值与 Release 页面提供的 `.sha256` 文件或 GitHub Asset Digest 逐字比对。

### 4. 软件内单次解除 MotW 与手动处理方案
- **软件内解除（推荐）**：当 `bin/ffmpeg.exe` 或 `bin/ffprobe.exe` 携带 MotW 时，FFmpeg 引擎管理弹窗内会显示 **「校验并解除标记」** 按钮。点击后应用会先实时校验两个文件的 SHA-256 完整性，仅在校验通过时解除这两个文件的互联网来源标记并复检结果。该操作**不会**作用于系统 PATH、其他程序或未通过校验的自定义文件。
- **Windows 文件属性手动处理（备用）**：也可右键 `bin\ffmpeg.exe` 与 `bin\ffprobe.exe` → **属性** → 勾选底部的 **「解除锁定」** → 确定。
- **企业终端防护目录扫描处理**：若解除 MotW 后「启动诊断」耗时仍大于 1500 ms，说明主因为终端防护按目录扫描。建议将便携包整体移至本机受信任工作目录，或联系 IT 管理员按内部合规流程将应用目录加入信任白名单。**切勿关闭 Windows Defender 或 SmartScreen 等系统全局安全功能。**

### 5. 软件内 FFmpeg 更新、回滚与自定义版本说明
- **软件内 FFmpeg 更新**：通过 `gyan.dev` 官方 HTTPS 源流式下载并严格校验压缩包 SHA-256 后解压安装，同时为旧版写入 `bin/backup/backup_meta.json` 校验元数据。由 Python 直接下载解压的文件默认不携带 Windows MotW，无需额外解除操作。
- **版本回滚**：回滚前会核对备份文件的 SHA-256 与成对版本一致性，拒绝已被修改或损坏的不可信备份，回滚后自动刷新缓存并重测硬件。
- **自定义 FFmpeg 版本**：若您手动替换了 `bin/` 中的 FFmpeg 或使用系统 PATH 中的 FFmpeg，软件会正常识别并允许继续使用；完整性校验会如实标注为“自定义版本”或“仅限便携 bin/ 管理”，不会阻断压制功能。

### 6. 如何重新检测硬件
更换显卡、更新显卡驱动或替换 FFmpeg 后，点击顶栏 `ⓘ` 图标 → **检测设备**右侧的 **「重新检测」** 即可刷新本机硬件编码器、零拷贝缩放与 AVX-512 缓存。

## 开源协议 (License)

本项目自有源代码与文档采用 [**MIT + No Capture License (`MITNC-1.1`)**](LICENSE)（Source-Available，非 OSI 开源协议；其中的 `NC` 代表 **No Capture** 而非 NonCommercial，商业使用对非受限方完全免费）。

> 第三方依赖与便携发布包中随附的 `FFmpeg` / `FFprobe` 二进制文件及 `pywebview` 等开源组件，仍各自遵循其原始上游协议。
