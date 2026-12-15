# rust/

FunScriptCast-Nexus 的 Rust 工程，也是当前产品的宿主与界面后端。

Workspace 含 5 个 crate：`nexus-core`（公共基础）、`nexus-host`（HTTP 服务、WebView 窗口、托盘、设置与更新）、`nexus-device`（BLE 设备直连、脚本播放同步、预设与动作引擎）、`nexus-dlna`（DLNA 媒体服务）、`nexus-library`（媒体库扫描与 ffprobe/ffmpeg 缩略图）。

```powershell
cargo check --workspace --offline
cargo test --workspace --offline
cargo run -p nexus-host --features ble
```

现状、测试口径与构建安装说明见 [docs/RUST-REWRITE-STATUS.md](../docs/RUST-REWRITE-STATUS.md)，目录职责见 [docs/REPO-LAYOUT.md](../docs/REPO-LAYOUT.md)，文档索引见 [docs/文档地图.md](../docs/文档地图.md)。打包请用仓库根的 `build/build_rust.ps1`。
