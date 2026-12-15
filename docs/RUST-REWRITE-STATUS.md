# Rust 版现状

> 2026-12-15 ｜ 分支 `refactor/foundation` ｜ 本文按剥离三模块后的仓库实态重写，取代 2026-10-20 的《Rust 全量重写：完成状态》。旧文中的 6 crate / 219 测试、视觉七环、AI 字幕与 Live Captions、pywebview 桥等均已过时。

## 1. 范围

- **当前产品是 Rust 版**：`rust/` 下的 `nexus-host` 可执行文件 + `ui-legacy/` 静态界面，由 `build/build_rust.ps1` 与 `build/installer/nexus-rust.iss` 打包（见 [README](../README.md)）。
- **已剥离**：AI 字幕（ASR / 翻译 / Live Captions）、视频 AI 识别（视觉 ONNX 链路）、adb 设备文件同步，及其模型、运行时、界面与文档。对应 Rust crate `nexus-subtitle`、`nexus-vision` 已删除；`nexus-host` 的 `lan`、`models`、`vision_service`、`subtitle_service`、`subtitle_http`、`sync` 模块已删除。
- **保留**：DLNA 媒体服务（含外挂 `.srt` / `.ass` / `.vtt` 字幕）、媒体库与内置 WebView 播放器、BLE 设备直连（ServeU / VorzePiston）、脚本播放同步、24 预设 / 爆发 / 随机 / 待机缓动 / 急停、设置 / 托盘 / 自启 / 更新。
- **旧 Python 实现仅作历史对照与兼容**：`host_server.py`、`app/`、`vendor/` 与精简后的旧打包链仍在仓库里，但不属于当前主产品；新功能只改 Rust 版。
- 版本号以仓库根 `version.json` 为准（当前 `versionName` 1.1.23、`versionCode` 124、`channel` dev）；Cargo workspace 的 `0.1.0` 是内部包版本，不用于界面/安装包。

## 2. Workspace 一览

| crate | 职责 | 本次测试数 |
|---|---|---:|
| `nexus-core` | 共享基础类型与工作区约定 | 0 |
| `nexus-device` | BLE 通道、设备协议、脚本同步引擎、快捷动作、预设播放、单一写者仲裁；`ble` feature 控制蓝牙依赖（btleplug） | 22 单元 + 33 对拍 |
| `nexus-dlna` | SSDP 发现、UPnP ContentDirectory、媒体流（Range）、外挂字幕；安全边界与 Python 版同口径 | 19 |
| `nexus-library` | 媒体库扫描、时长/缩略图（调用 ffprobe/ffmpeg）、观看进度 | 6 |
| `nexus-host` | HTTP API、静态资源、WebView2 窗口、托盘、设置、自启、系统信息、更新、DLNA/媒体库服务接线 | 49（bin 单元测试） |
| **合计** | | **129** |

数据来自 2026-12-15 在 `rust/` 下执行的 `cargo test --workspace --offline`：**129 passed / 0 failed / 0 ignored**；同一轮 `cargo check --workspace --all-targets --offline` 为 0 warning / 0 error。

## 3. 运行形态

- 单进程 `nexus-host.exe`：`tao` + `wry` 创建 WebView2 真窗口（1280×840）并驻留托盘；release 为 GUI 子系统，不弹控制台；日志写 `var/logs/host.log`。
- 界面是 `ui-legacy/` 的四页：**仪表盘**、**视频联动**（`data-page=library`）、**DLNA 服务器**、**设置**。界面由本地宿主提供，不依赖外网。
- 本地 HTTP 服务默认 `127.0.0.1:8890`（可用 `NEXUS_BIND` 覆盖；设 `NEXUS_NO_WINDOW=1` 时不建窗口，改为浏览器打开界面）。
- HTTP API 按域提供：`/api/state`、`/api/settings`、`/api/logs`、`/api/device/*`、`/api/sync/*`（**BLE 脚本同步**，仍保留）、`/api/quick`、`/api/preset`、`/api/library/*`、`/api/dlna/*`、`/api/update/*`、`/api/v2/*` 等。
- 已移除的接口有意返回 404：旧 `/api/models/*`、`/api/vision/*`、`/api/subtitle/*`、`/api/sync/devices|connect|disconnect|run`（adb 文件同步）。`/api/device/connect` 只返回 `ok/state`；同步状态不再输出 `live` / `live_coverage_ms` 字段。
- 设备层已无 AI live 通道：`SyncEngine` 只保留脚本播放同步；急停仍会阻断脚本发帧（对拍用例 `estop_blocks_script_frames`）。

## 4. 构建与安装

- **Rust 产品**：`powershell -ExecutionPolicy Bypass -File build\build_rust.ps1`。需要 Rust 工具链、Inno Setup 6、PATH 中的 `ffmpeg` / `ffprobe`；脚本执行 `cargo build -p nexus-host --release --features ble`，组装 `artifacts/app-rust/`（`FunScriptCast-Nexus.exe`、`version.json`、`README.md`、`ui-legacy/`、`ffmpeg.exe`、`ffprobe.exe`），再编译 `build/installer/nexus-rust.iss` 到 `artifacts/installer-rust/`。`-NoBuild` / `-NoCompile` 可跳过对应阶段。
- 安装器按用户安装到 `{localappdata}\Programs\FunScriptCast-Nexus`；只装程序文件与 `var\data` / `var\logs` / `var\run` 三个空目录。升级时 `InstallDelete` 会清理旧版残留（`runtime`、`vision-runtime`、`ui`、`vendor\subtitle`、`vendor\vision`、`vendor\audiocpp`、`vendor\llama*`、`tools\adb`、`var\data\subtitle_config.json` 等）；**不删除**用户数据与旧版遗留的 `models\`（不再使用，可手动删除）。
- **ffmpeg/ffprobe 是 Rust 媒体库的必需外部工具**（时长/缩略图），由构建机 PATH 复制进包，不放在仓库内。`vendor/mpv` / `libmpv` 只服务于旧 Python 媒体库，Rust 版不依赖。
- **旧 Python 构建链**（`build\build_exe.ps1`、`build\build_installer.ps1`、`build\installer\setup.iss`、`build\nexus.spec`）已去掉三模块与 Python runtime，仅作历史兼容保留，不是当前产品的发布路径。

## 5. 数据与路径

- 运行数据都在安装目录的 `var\` 下：`var/data/integrated_settings.json`（设置）、`var/logs/host.log`（日志）、`var/run/`（运行态）；预设脚本为 `ui-legacy/presets.json`。
- `paths.rs` 以 `ui-legacy/index.html` + `rust/Cargo.toml` 为仓库锚点，打包目录以 exe 所在目录为根；源码运行与安装版遵循同一套 `var\{data,logs,run}` 约定。
- 升级不覆盖 `var\`；备份/迁移拷 `var\data\` 即可。

## 6. 验证边界

- 已验证：Rust workspace 全量测试（129 通过）、全 target `cargo check` 无警告、`cargo build -p nexus-host --release --features ble --offline` 成功。
- 本轮是**剥离式重构**，未在真机上重新验收 BLE 连接/动作下发、头显 DLNA 播放与安装包覆盖升级；发版前仍需按 [docs/DEVICE-PORT.md](DEVICE-PORT.md) 与 [docs/review/视频联动-一致性核对清单.md](review/视频联动-一致性核对清单.md) 做手工回归。
- 测试数与命令以当前仓库为准；历史文档中的 219 / 51 等数字均为 2026-10 的口径。

## 7. 相关文档

- 文档索引：[文档地图.md](文档地图.md)
- 目录结构：[REPO-LAYOUT.md](REPO-LAYOUT.md)
- 第三方组件与许可：[THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md)
- 设备层移植记录（历史）：[DEVICE-PORT.md](DEVICE-PORT.md)（文中“同步”= BLE 脚本播放同步，不是 adb 文件同步）
