# 第三方组件与许可声明（THIRD-PARTY-NOTICES）

> 本文件是 **当前 Rust 产品**（`build/build_rust.ps1` + `build/installer/nexus-rust.iss`）的随包组件与 Cargo 依赖许可台账，2026-12-15 按剥离后的实际分发内容重写。
> 2026-12-15 起已移除 AI 字幕、视频 AI 识别（视觉）与 adb 设备文件同步；旧版 Python runtime 包清单、AI 模型/运行时下载项、字幕参考项目台账不再适用，已从本文件删除。历史快照见 `docs/交接文档-Rust版-2026-10-22.md` 等存档。
> 本项目自身代码以 **MIT** 发布，见仓库根 `LICENSE`（Copyright (c) 2026 wanfneg）。

## 1. 当前 Rust 安装包随包内容

`nexus-rust.iss` 的 `[Files]` 只装六类文件：宿主 exe、`ffmpeg.exe`、`ffprobe.exe`、`version.json`、`README.md`、`ui-legacy/*`。没有模型、Python 运行时、AI/视觉/翻译运行时、adb 或 libmpv。

| 组件 | 许可证 | 版权 / 来源 | 许可文本位置 |
|---|---|---|---|
| FunScriptCast-Nexus 宿主 exe、`ui-legacy/` 自有代码与素材 | MIT | Copyright (c) 2026 wanfneg（仓库根 `LICENSE`） | 仓库根 `LICENSE` |
| `ffmpeg.exe`、`ffprobe.exe`（媒体库时长/缩略图必需，随包） | **GPLv3**（本机实测为 `ffmpeg 9.0-full_build-www.gyan.dev`，configure 含 `--enable-gpl --enable-version3`） | FFmpeg 项目与贡献者；构建包由 gyan.dev 提供 | **未随安装包附带 ffmpeg 的许可文本或源码获取说明**，见下方“合规待办” |
| Inter 字体（`ui-legacy/fonts/inter-*.woff2`） | SIL OFL-1.1 | Copyright (c) 2016 The Inter Project Authors | `ui-legacy/fonts/LICENSE-Inter-OFL.txt`（随包） |
| JetBrains Mono 字体（`ui-legacy/fonts/jetbrains-mono-*.woff2`） | SIL OFL-1.1 | Copyright 2020 The JetBrains Mono Project Authors | `ui-legacy/fonts/LICENSE-JetBrainsMono-OFL.txt`（随包） |
| Space Grotesk 字体（`ui-legacy/fonts/space-grotesk-*.woff2`） | SIL OFL-1.1 | Copyright 2020 The Space Grotesk Project Authors | `ui-legacy/fonts/LICENSE-SpaceGrotesk-OFL.txt`（随包） |
| 界面图标（`index.html` 内联 Lucide SVG sprite） | ISC | Copyright (c) 2026 Lucide Icons and Contributors；由 `tools/gen_lucide_sprite.py` 生成 | `ui-legacy/LICENSE-Lucide-ISC.txt`（随包） |
| WebView2 Runtime | Microsoft 软件许可（系统组件，**不随本安装包分发**） | Microsoft | 由 Windows/用户安装的 Edge WebView2 Runtime 提供；安装器不打包 |
| 安装器构建工具：Inno Setup 6 | Inno Setup License（允许免费分发其生成的安装包） | Jordan Russell / Martijn Laan | 构建期工具，不进入安装目录；许可见 Inno Setup 安装目录 `license.txt` |

### 合规待办（发布前须补齐，属构建/安装器范畴，本文只登记）

- **ffmpeg/ffprobe 是 GPLv3 构建**：`build_rust.ps1` 直接复制构建机 PATH 中的 gyan.dev full build。对外分发安装包时，须随附 GPLv3 许可文本、提供对应源码获取方式（或书面要约），并确保分发的二进制与许可要求一致。当前 `nexus-rust.iss` 只复制 exe，**未包含任何 ffmpeg 许可/来源说明**。
- 当前安装器也未把仓库根 `LICENSE` 复制进安装目录；安装后的 `README.md` 中的 `LICENSE` 链接指向仓库相对路径。

### Rust / Cargo 依赖

当前 workspace 解析（2026-12-15，`cargo metadata --format-version 1 --offline --filter-platform x86_64-pc-windows-msvc --features nexus-host/ble`）共 224 个包：5 个 workspace 自有 crate（MIT，见 `rust/Cargo.toml` 的 `[workspace.package] license = "MIT"`）+ **219 个第三方 Cargo 包**。完整锁定版本见 `rust/Cargo.lock`；各包来源与许可声明可通过以下命令复核：

```powershell
cd rust
cargo metadata --format-version 1 --offline --filter-platform x86_64-pc-windows-msvc --features nexus-host/ble
```

219 个第三方包在各自 `Cargo.toml` 中声明的许可分布（`license` / `license.expression` 字段；不含需逐包阅读 LICENSE 文本才能确认的细节）：

| 声明的许可证 | 包数 |
|---|---:|
| MIT OR Apache-2.0 | 116 |
| MIT | 42 |
| Unicode-3.0 | 18 |
| Apache-2.0 OR MIT | 13 |
| Unlicense OR MIT | 3 |
| Apache-2.0 | 2 |
| Apache-2.0 OR ISC OR MIT | 2 |
| BSD-3-Clause OR Apache-2.0 | 2 |
| ISC | 2 |
| MIT OR Apache-2.0 OR Zlib | 2 |
| MIT OR Zlib OR Apache-2.0 | 2 |
| MIT/Apache-2.0 | 2 |
| Zlib OR Apache-2.0 OR MIT | 2 |
| (MIT OR Apache-2.0) AND Unicode-3.0 | 1 |
| 0BSD OR MIT OR Apache-2.0 | 1 |
| Apache-2.0 AND ISC | 1 |
| Apache-2.0 AND MIT | 1 |
| Apache-2.0 OR BSL-1.0 | 1 |
| BSD-3-Clause | 1 |
| CC0-1.0 OR MIT-0 OR Apache-2.0 | 1 |
| CDLA-Permissive-2.0 | 1 |
| MIT AND BSD-3-Clause | 1 |
| MIT/Apache-2.0/BSD-3-Clause | 1 |
| Zlib | 1 |
| **合计** | **219** |

说明：

- 上表仅为元数据声明汇总，未发现 GPL/AGPL 类声明，但不代替逐包核验；正式对外发布前应按锁定的 Cargo.lock 保存相应 LICENSE/NOTICE 文本。
- 关键直接依赖（2026-12-15 快照）：`axum`、`tokio`、`tokio-util`、`serde` / `serde_json`、`tower-http`、`tracing` / `tracing-subscriber`、`anyhow`、`reqwest`（rustls）、`image`、`open`、`rfd`、`wry`、`tao`、`tray-icon`、`muda`、`raw-window-handle`、`windows`、`nexus-device/dlna/library`；BLE 依赖 `btleplug`（MIT/Apache-2.0/BSD-3-Clause）；构建期 `winresource`；测试期 `tower`。
- `cargo metadata` 默认不过滤平台时会解析非 Windows 的可选依赖，数量会不同；本表口径是 Windows x64 + `nexus-host/ble`。

## 2. 已移除、不再随包或由本程序提供的组件（2026-12-15）

以下旧记录对应的代码、模型、运行时与下载入口均已剥离；若收到旧版本安装包，其组件以旧版随附的许可文本为准。

| 旧组件 | 旧许可（仅历史） | 处置 |
|---|---|---|
| AI 字幕模块及其翻译/ASR 依赖（`vendor/subtitle`、`vendor/audiocpp`、`vendor/llama*`、`models/` 的 Qwen3-ASR / Sakura / Hy-MT2 等） | 各自原许可（如 llama.cpp MIT、audio.cpp Apache-2.0；模型许可以模型卡为准） | 代码与模型已从仓库/安装包移除，不再提供下载；旧模型如残留 `models\` 可手动删除 |
| 视频 AI 识别（`vendor/vision`、ORT/DirectML、GoblinTrain/JEPA 权重） | 各自原许可 | 已移除，不再随包或运行 |
| adb 设备文件同步（`tools/adb`、`vendor/dlna` 的同步模块） | Apache-2.0（adb） | 已移除；BLE 脚本播放同步保留（`nexus-device` 等，自有代码） |
| 旧 Rust 安装器的 Python embeddable runtime 及 51 个 Python 包清单、R69/R118 字幕相关记录 | PSF-2.0 及各包许可（历史） | 当前 Rust 安装包不含 Python；相关清单不再适用 |
| 字幕参考项目台账（realtime-subtitle、VideoCaptioner、sub-title 等） | 各自原许可（历史） | 随字幕模块移除，不再列册 |

## 3. 旧 Python 兼容构建（仅历史对照，不是当前发布物）

仓库仍保留精简后的旧 Python 宿主与旧打包链（`build/build_installer.ps1` → `build/build_exe.ps1` / `nexus.spec` → `setup.iss`），不用于当前对外安装包，也**不是**本文件第 1 节 SBOM 的覆盖对象。若重建或分发该兼容包，须按实际 PyInstaller 产物重新核对并补全：

- Python 3.10.0 运行时（PyInstaller 打进 EXE，PSF-2.0）；PyInstaller 6.22.2（GPL-2.0-or-later，含允许分发所生成程序的运行时例外）；
- 实际被收集进 EXE 的第三方 Python 包（例如 `pywebview` 6.2.1 BSD-3-Clause、`bottle` 0.13.4 MIT，以及 `bleak`、`winrt-*`、`pythonnet` / `clr_loader` 等，许可以各自 dist-info 为准）；
- `vendor/mpv/libmpv-2.dll`（旧 Python 媒体库探测用；**LGPL-2.1+**，zhongfly/mpv-winbuild 的 `mpv-dev-lgpl` 变体；许可文本见 `vendor/mpv/LICENSE.LGPL-2.1.txt`、`LICENSE.GPL-2.0.txt`、`mpv-Copyright.txt`）——旧 `setup.iss` 仍会分发它，Rust 产品不分发也不依赖；
- `ui-legacy/` 字体（OFL-1.1）与 Lucide 图标（ISC）同第 1 节；
- `build/nexus.spec` 仍使用 `tools/icon.ico` 与 `build/_pyi_patch.py`（仅旧 Python 3.10 打包兼容补丁）。

旧 Python 宿主自身的 `vendor/dlna`、`vendor/device`、`vendor/player` 源码随仓库保留，其许可按各目录说明/上游为准。

## 4. 维护说明

- 新增随包第三方组件或素材：在本文件第 1 节加一行，把许可文本落到对应目录，并确认 `build_rust.ps1` / `nexus-rust.iss` 会随包复制；更新 [文档地图](文档地图.md)。
- 升级 Cargo 依赖后重新运行上面的 `cargo metadata` 命令，更新 219 等计数与分布；不要手抄猜数。
- ffmpeg/ffprobe 从构建机 PATH 复制，版本与构建配置可能随机器变化：发版前用 `ffmpeg -version`、`ffprobe -version` 复核 GPL 状态并补齐许可合规材料。
- 目录内随附的许可证文本应逐字取自上游官方文件，不要手抄改写。
- 旧 Python 兼容构建若重新启用为发布物，必须重新生成其独立 SBOM；不要把第 3 节当成可直接发布的完整清单。
