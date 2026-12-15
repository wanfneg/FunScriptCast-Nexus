# FunScriptCast-Nexus

本项目由我个人借助 AI 工具开发。个人精力的付出、AI 工具的使用都有成本，而项目**免费**提供给大家使用。

欢迎大家体验，并提出 **BUG 反馈、功能需求、优化建议**。也欢迎大家投喂白饭给大肥鱼，助力项目开发。

<p align="center">
  <img src="docs/sponsor/sponsor.jpg" alt="梗图与赞助码" width="880">
</p>

**沟通渠道**：QQ `2831691505`
---
面向 VR 观影的 PC 端控制中枢：**DLNA 媒体服务 + 媒体库/内置播放器 + BLE 设备直连**。

- 下载安装包：[Releases](https://github.com/wanfneg/FunScriptCast-Nexus/releases/latest)（Windows 10/11 x64）
- 源码即本仓库（公开）；当前产品是 Rust 版（`rust/` 宿主 + `ui-legacy/` 界面），构建与开发说明见文末

> **版本说明（2026-12-15）**：本仓库已移除 AI 字幕、视频 AI 识别（视觉）与 adb 设备文件同步，以及它们的模型、运行时和界面；旧的 Python 实现与文档仅作历史参考。当前功能以下文为准。

## 快速上手

**① 安装** —— 下载 `FunScriptCast-Nexus-Setup-*.exe` 按向导安装。默认装到 `%LOCALAPPDATA%\Programs\FunScriptCast-Nexus`（可改目录），不需要管理员权限。安装包已带 ffmpeg/ffprobe；界面使用系统 WebView2（Win11 自带，Win10 若缺失请安装 Edge WebView2 Runtime）。

**② DLNA 投屏（可选）** —— 打开「DLNA 服务器」页，添加视频根目录并启动服务。同一局域网里的头显 / 播放器（DeoVR 等）会发现 `FunScriptCast-DLNA`；视频同目录的外挂字幕（.srt / .ass / .vtt）可直接切换。

**③ 媒体库与设备联动** —— 在「设置 → 媒体库」添加目录，回「视频联动」页浏览海报墙并点开视频（内置播放器）；在「设置 → 设备」点「扫描并连接」直连 BLE 设备，即可按脚本进度联动。预设、爆发、待机缓动与一键急停在联动页下方。

## 功能一览

### DLNA 媒体服务

- SSDP 自动发现 + UPnP 目录浏览，**DeoVR 兼容**（UTF-8 中文文件名不乱码）。
- 视频同目录的外挂字幕（.srt / .ass / .vtt）播放时可直接切换。
- 媒体根目录可加多个；路径带引号/空格自动规整；默认端口 8899，可在页面修改。
- 服务状态、本机地址、媒体根与服务日志集中在「DLNA 服务器」页；仪表盘可快捷启停。

### 视频联动（媒体库 · 内置播放器 · BLE 设备直连）

- **媒体库**：扫描本地与网盘挂载目录，本地磁盘生成缩略图海报墙（时长/缩略图由随包 ffmpeg/ffprobe 提供），网络盘只列文件名、不逐文件探测；支持 16:9 / 4:3 卡片与观看进度。
- **内置播放器**：应用内直接播放（WebView `<video>`，无需外部播放器），支持选择 .funscript 脚本、倍速、画中画、小窗与全屏；时间轴热力图可点击跳转。HEVC/10bit 等编码若打不开，可改用 DeoVR 等通过 DLNA 播放。
- **BLE 设备直连**：ServeU / VorzePiston 等设备直连 PC（无需手机）。脚本按**段一帧**机制与视频进度同步下发，支持 24 预设、爆发、随机、待机缓动、一键爆发、一键急停，行为与手机端对齐；设置页提供扫描/连接、跳过静止段、方向反转、VorzePiston 模式、电机狂暴模式（默认关闭）与手动位置/延迟控制。
- **预设与联动**：预设配速、输出上限等设置可与预设/爆发联动。

### 控制台与系统集成

- **仪表盘**：DLNA 服务状态、CPU/内存/GPU 资源、运行时长、快捷启停与最近事件。
- **托盘**：关闭窗口最小化到托盘；可设启动时隐藏主窗口、开机自启。
- **设置**：通用启动、设备、手动控制、缓动、媒体库、更新、关于。
- **更新**：在「设置 → 更新」手动检查并下载安装。

## 常见问题

| 现象 | 处置 |
|---|---|
| 头显找不到 DLNA | 确认 PC 与头显在同一局域网；查看「DLNA 服务器」页的监听端口/本机地址，并在 Windows 防火墙放行；服务需处于运行状态 |
| 视频没有缩略图 | 官方安装包已带 ffmpeg/ffprobe；缺失时重新安装或把 ffmpeg.exe、ffprobe.exe 放到程序目录。网络盘只列文件名，不生成缩略图 |
| 内置播放器打不开视频 | 可能是编码不受支持（HEVC/10bit），或 DLNA 服务没在跑；可改由 DeoVR 等通过 DLNA 播放 |
| 找不到 BLE 设备 / 连不上 | 确认系统蓝牙已开、适配器可用，设备未被手机占用；在「设置 → 设备」重试「扫描并连接」或「刷新」 |
| 想彻底重来 | 退出程序后删除安装目录里的 `var\data\`（设置会恢复默认）。旧版遗留的 `models\` 安装器不会删除，确认不需要后可手动删除以释放空间 |

## 数据与升级

- 数据都在安装目录：设置 `var\data\integrated_settings.json`，日志 `var\logs\`，运行态 `var\run\`。
- 升级 = 直接装新包：覆盖程序文件，保留 `var\` 下的用户数据；升级前备份 `var\data\` 更稳妥。
- 备份换机：拷走 `var\data\` 即可。卸载时 `var\` 也会保留，如需清净请手动删除。
- 旧版 AI 字幕/视觉运行时与模型不再随包；新版安装器会清理部分旧版运行时目录（详见 `build/installer/nexus-rust.iss`）。

## 给开发者

- **构建 Rust 产品**：`powershell -ExecutionPolicy Bypass -File build\build_rust.ps1`（需要 Rust 工具链、Inno Setup 6，以及 PATH 中的 ffmpeg/ffprobe）。产物在 `artifacts\app-rust\` 与 `artifacts\installer-rust\`；`-NoBuild` / `-NoCompile` 可跳过对应步骤。
- **测试**：`cd rust; cargo test --workspace --offline`（各 crate 的测试数见 [docs/RUST-REWRITE-STATUS.md](docs/RUST-REWRITE-STATUS.md)）。
- **旧 Python 实现**：`host_server.py`、`app/`、`vendor/dlna/` 等与旧打包链（`build\build_exe.ps1`、`build\build_installer.ps1`、`build/installer/setup.iss`）仍在仓库中，已剥离三模块、仅作历史对照/兼容构建，不是当前产品。
- 文档索引与权威性：[docs/文档地图.md](docs/文档地图.md)
- 仓库目录结构与新增文件该放哪：[docs/REPO-LAYOUT.md](docs/REPO-LAYOUT.md)
- 第三方组件与许可证台账：[docs/THIRD-PARTY-NOTICES.md](docs/THIRD-PARTY-NOTICES.md)
 - 项目以 MIT 许可发布，许可见仓库根 `LICENSE`（Copyright (c) 2026 wanfneg）。历史设计与审查资料见 `docs/design/`、`docs/review/`、`docs/dev-archive/`、`docs/dev-history/`（均为只读存档）。
