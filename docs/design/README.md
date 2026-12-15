# docs/design — 设计规格与过程史料

> **历史设计档案（2026-12-15 标注）｜不是当前 UI 规格。** 本目录保留 2026-09 至 2026-10 的设计规格、草图与过程截图。
> 2026-12-15 已整体剥离 AI 字幕、视觉识别与 adb 设备文件同步；`_shots/` 中部分截图仍带有旧版 6 页导航（含「AI 字幕」「设备同步」）或字幕相关图标，**不代表当前界面**。当前界面为 `ui-legacy/` 的 4 页（仪表盘、视频联动、DLNA 服务器、设置），以实现为准。

## 内容

| 路径 | 说明 | 状态 |
|---|---|---|
| [DESIGN_SPEC.md](DESIGN_SPEC.md) | 初版设计（2026-09-09） | 历史；令牌以 `ui-legacy/styles.css` 为准 |
| [VIDEO-LINK-SKETCH-SPEC.md](VIDEO-LINK-SKETCH-SPEC.md) | 联动页实现期草图规格（2026-10-01） | 历史；已实现并多轮调整 |
| `architecture.html` / `architecture.json` / `prototype.html` | 架构与交互原型 | 过程史料 |
| `video-link-sketch-v1.html` / `video-link-sketch.drawio.xml` | 视频联动草图 | 过程史料 |
| `_*_probe.py`、`_selfcheck.js`、`_syntax_probe.js`、`_demo_*.json` | 设计期探针与演示数据 | 只读史料，可能依赖已移除的旧服务 |
| `_shots/` | 33 张设计过程截图 | 过程史料；部分含已剥离模块的旧导航 |

新增现行设计文档时，请在 `docs/` 重新建立现状说明，不要继续把本目录当现行规格。
