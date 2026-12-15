# 仓库目录结构与路径边界（2026-12-15 更新）

> 目标：当前产品源码 / 历史实现 / 文档 / 构建工具 / 构建产物 / 运行数据各有唯一归属。
> 调整顶层目录或新增目录时，同步本文件与 [文档地图](文档地图.md)。
> 当前产品是 Rust 版；旧 Python 实现与旧打包链仍保留，但只作历史对照/兼容构建，不是当前对外产品。
> 2026-12-15 已剥离 AI 字幕、视频 AI 识别（视觉）、adb 设备文件同步及其模型、运行时、工具和界面。

## 顶层

```
FunScriptCast-Nexus/
├─ rust/              【当前产品】Rust workspace：宿主、设备、DLNA、媒体库
├─ ui-legacy/         【当前产品】四页界面（仪表盘 / 视频联动 / DLNA 服务器 / 设置）
├─ build/             Rust 构建脚本 + 旧 Python 打包脚本与 Inno 安装器配置
├─ host_server.py     【旧 Python】宿主入口（历史对照/兼容构建）
├─ app/               【旧 Python】宿主核心包（config / bridge / api / web static）
├─ vendor/            旧 Python 侧子系统源码：device / dlna / mpv / player
├─ start.bat          【旧 Python】绿色启动器（兼容构建仍复制）
├─ web/               Vite + React + TS 草稿（非当前发布界面；当前用 ui-legacy/）
├─ tools/             开发脚本、图标、字体/mpv 获取脚本与历史发布说明
├─ tests/             旧 Python 与界面静态/冒烟测试（Rust 测试在各 crate 内）
├─ docs/              全部文档（索引见 docs/文档地图.md）
├─ models/            本机遗留的旧 AI 字幕模型（已剥离、不入库、可手动删除）
├─ artifacts/         构建产物（gitignore）：app、app-rust、installer、installer-rust 等
├─ var/               运行数据（gitignore）：data/ logs/ run/
├─ dist/ build/.cache/ build/work/   打包中间产物与暂存（gitignore）
├─ .venv/             旧 Python 构建环境（gitignore）
├─ version.json       版本号（versionName / versionCode / channel）
├─ LICENSE            MIT（当前项目的许可）
├─ README.md          对外说明
└─ AGENTS.md          协作规约
```

## 当前产品（Rust）

### `rust/`（`cargo test --workspace --offline` 的测试都在各 crate 内）

| crate | 职责 |
|---|---|
| `nexus-core` | 公共基础类型与序列化工具 |
| `nexus-device` | BLE 设备直连、协议、脚本播放同步引擎、预设/快捷动作、仲裁；`ble` feature 启用 `btleplug` |
| `nexus-dlna` | DLNA/UPnP 媒体服务：SSDP、HTTP、目录与媒体库（外挂 .srt/.ass/.vtt 字幕在此侧） |
| `nexus-library` | 媒体库扫描、海报/缩略图与时长探测（调用外部 `ffprobe`/`ffmpeg`） |
| `nexus-host` | 桌面宿主：Axum HTTP API、WebView2 窗口（tao + wry）、托盘、自启、设置、更新、日志 |

- 入口：`rust/crates/nexus-host/src/main.rs`；绑定 `127.0.0.1:8890`（`NEXUS_BIND` 可覆盖）；`NEXUS_NO_WINDOW=1` 时不建窗口。
- 界面资源：`ui-legacy/index.html`（四页）、`app.js`、`styles.css`、`redesign.css`、`presets.json`、`fonts/`、图标与 Lucide 许可文本。宿主按 `paths.rs` 定位 `ui-legacy/`。
- 外部工具：`ffmpeg.exe`、`ffprobe.exe` 放在宿主 exe 同目录（Rust 媒体库时长/缩略图必需）；系统 WebView2 运行时为前置条件。Rust 产品**不依赖** libmpv、Python、模型或任何 AI 运行时。
- 构建：`build/build_rust.ps1`（`cargo build -p nexus-host --release --features ble` → 组装 `artifacts/app-rust/` → ISCC 调 `build/installer/nexus-rust.iss` → `artifacts/installer-rust/`）。需要 Rust 工具链、Inno Setup 6、PATH 中的 ffmpeg/ffprobe；`-NoBuild` / `-NoCompile` 跳过对应步骤。
- 安装：`nexus-rust.iss` 装到 `{localappdata}\Programs\FunScriptCast-Nexus`（可改），只装 exe、ffmpeg/ffprobe、version.json、README、`ui-legacy\*` 并建 `var\{data,logs,run}`。

### 运行数据与路径边界（Rust）

- 一律在安装目录（或仓库根开发态）下的 `var/`：`var/data/integrated_settings.json`（设置）、`var/logs/host.log`、`var/run/`。源码定义：`rust/crates/nexus-host/src/paths.rs`。
- 打包产物：`artifacts/app-rust/` 是 `nexus-rust.iss` 的 `StageDir` 源目录，`artifacts/installer-rust/` 是安装器输出。`artifacts/`、`rust/target/`、`var/` 全部 gitignore。
- `models/` 不是当前产品资产：本机残留的旧 AI 字幕模型（约 8.5GB，ignored）；新版安装器不会安装或删除它，确认不需要可手动删除。当前产品不下载、不读取任何模型。
- `web/` 是 Vite/React 草稿（非当前发布链）；不要把它与 `ui-legacy/` 混淆。`web/node_modules`、`web/dist` 不入库。

## 旧 Python 实现与兼容构建（非当前产品）

`host_server.py` + `app/` 是旧宿主；`vendor/` 下保留：

| 路径 | 说明 | 现状 |
|---|---|---|
| `vendor/dlna/` | 独立 VR-DLNA 实现（`vr_dlna.py`、`app_paths.py`、`tray_icon.py`） | 保留；可独立运行；旧宿主与 Rust 均含 DLNA 能力，但 Rust 不调用这些 Python 文件 |
| `vendor/device/` | 旧 Python BLE 协议/脚本播放同步/预设动作（对应 Rust `nexus-device`） | 保留，供旧宿主 |
| `vendor/player/` | 旧 Python 媒体库与 libmpv 封装（`library.py`、`mpv.py`） | 仅旧宿主；Rust 用内置 WebView 播放器 |
| `vendor/mpv/` | 旧 Python 媒体库探测用 `libmpv-2.dll`（约 100MB，不入 Git，`tools/fetch_mpv.ps1` 获取）与许可文本、README | 仅旧 Python 构建分发；Rust 不需要 |

已移除、不要补回：`vendor/subtitle`、`vendor/vision`、`vendor/llama*`、`vendor/audiocpp`、`vendor/player/lc_capture.py`、`tools/adb`、`tools/vision`、`tools/wheels`、`build/qq-promo*`、`docs/screenshots` 及三模块专项手册。

旧打包链仍可使用（保留兼容构建）：

- `build/build_installer.ps1` → `build/build_exe.ps1`：用 `.venv\Scripts\python.exe` 跑 PyInstaller（`build/nexus.spec` + `build/_pyi_patch.py`，仅 Python 3.10 PyInstaller 需要），组装 `artifacts/app/`（EXE + `ui-legacy/` + `vendor/` + `tools/` + 启动器/版本/README）；不打包任何已剥离模块，不再建 models/.venv junction；旧的 make_runtime 已删除，不参与构建。
- `build/installer/setup.iss`：旧 Python 安装器（Inno Setup 6），输出 `artifacts/installer/`；仍随包 `vendor/mpv/libmpv-2.dll`（旧媒体库探测用），与 Rust 安装器不同。
- 旧 Python 构建变量：`version.json` 是版本来源；不 `-NoBump` 时会调 `tools/bump_version.ps1`；产物目录 `artifacts/app`。
- 旧宿主数据目录与 Rust 不同（由 `app/user_paths.py` 决定）；迁移或排障时不要套用 Rust 的 `paths.rs`。
- 旧实现的入口、接口、数据与内部默认值只作历史参考；当前产品改动一律以 Rust + `ui-legacy/` 为准。

## `tools/`（保留项）

| 路径 | 用途 |
|---|---|
| `bump_version.ps1` | 旧 Python `build_exe.ps1` 使用的版本号递增 |
| `check_cross_repo_consistency.py` | 与手机端/头显端仓库同名文件的 SHA256 对照，信息性检查，不是 CI 门禁 |
| `fetch_fonts.py` | 生成 `ui-legacy/fonts.css` 并获取 Inter / JetBrains Mono / Space Grotesk（OFL） |
| `fetch_mpv.ps1` | 下载旧 Python 用的 LGPL 版 libmpv（`vendor/mpv/libmpv-2.dll`）；Rust 不需要 |
| `gen_lucide_sprite.py` | 生成 `ui-legacy/index.html` 的内联 Lucide 图标 sprite（ISC） |
| `make_icon.py` | 生成应用图标（`icon*.png`、`icon.ico`、`ui-legacy/icon.png`） |
| `icon.ico`、`icon*.png` | 安装器 / 宿主 / 界面图标（`nexus-rust.iss`、`nexus.spec`、`nexus-host/build.rs` 使用） |
| `release_notes.md` | Python 期 1.0.x 发布说明，历史存档（文首有时效提示） |
| `.lucide-cache/`、`__pycache__/` | 工具缓存，gitignore，不入库 |

## `build/`

| 路径 | 归属 | 说明 |
|---|---|---|
| `build_rust.ps1`、`installer/nexus-rust.iss` | 当前产品 | Rust 宿主与安装器构建 |
| `build_exe.ps1`、`build_installer.ps1`、`nexus.spec`、`_pyi_patch.py` | 旧 Python 兼容 | 旧宿主单文件 EXE 与 `artifacts/app` 组装；_pyi_patch 是 Python 3.10 + PyInstaller 的兼容补丁 |
| `installer/setup.iss` | 旧 Python 兼容 | 旧 Python 安装器 |
| `installer/Languages/ChineseSimplified.isl` | 共用 | Inno Setup 简体中文语言包 |
| `.cache/`、`work/`、`__pycache__/` | 构建暂存 | gitignore，不入库 |

`build/qq-promo/` 与 `build/qq-promo-render/` 是已删除的旧版宣传素材目录（含三模块截图），不要再创建。

## `docs/`

| 路径 | 说明 |
|---|---|
| [文档地图](文档地图.md) | 文档索引、权威性与开发纪律（**先看这个**） |
| [RUST-REWRITE-STATUS.md](RUST-REWRITE-STATUS.md) | Rust 现状：范围、测试、运行、构建安装 |
| [REPO-LAYOUT.md](REPO-LAYOUT.md) | 本文件 |
| [THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md) | 随包第三方组件与 Cargo 许可台账 |
| [DEVICE-PORT.md](DEVICE-PORT.md) | 设备层 Rust 移植历史记录（“同步”= BLE 脚本播放同步） |
| `交接文档-2026-10-19.md`、`交接文档-Rust版-2026-10-22.md` | 历史交接快照（顶部有时效声明） |
| `design/`、`review/`、`dev-archive/`、`dev-history/` | 只读历史存档；各目录有 README 说明；截图/报告可能含已剥离模块 |
| `sponsor/` | README 赞助图素材 |

`docs/screenshots/` 已删除（旧 UI 五张截图均含已剥离的字幕/同步入口）；当前文档不引用旧界面截图。

## 新增文件放哪

- Rust 代码 → `rust/crates/nexus-*/src/`；测试放对应 crate 的 `tests/` 或 `#[cfg(test)]` 模块。
- 界面 → `ui-legacy/`（当前产品）；`web/` 若被弃用不再扩展。旧 Python 兼容修复 → `host_server.py`、`app/`、`vendor/<子系统>/`。
- 构建/安装器 → `build/`、`build/installer/`；新工具 → `tools/`；旧 Python 与界面测试 → `tests/`。
- 现状文档 → `docs/` 顶层并在 [文档地图](文档地图.md) 登记；历史目录 `design/`、`review/`、`dev-archive/`、`dev-history/` 已冻结，只加时效声明、不追加新内容。
- 产物只写 `artifacts/`，运行数据只写 `var/`，暂存写 `build/.cache/`，三者都已 gitignore。模型/运行时资产不再随仓库或安装包分发。
