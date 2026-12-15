//! HTTP 路由。逐条对应 Python `host_server.py` 的 `if path == "/api/..."` 链。

use std::collections::HashMap;
use std::sync::Arc;

use axum::extract::{Query, State};
use axum::http::StatusCode;
use axum::response::{IntoResponse, Response};
use axum::Json;
use serde_json::{json, Value};

use crate::state::{apply_device_settings, AppState};

type St = State<Arc<AppState>>;

fn ok(v: Value) -> Response {
    Json(v).into_response()
}

fn bad(msg: impl Into<String>) -> Response {
    (
        StatusCode::BAD_REQUEST,
        Json(json!({"ok": false, "error": msg.into()})),
    )
        .into_response()
}


// ---------------------------------------------------------------- 状态


pub async fn state(State(st): St) -> Response {
    let settings = st.settings.get();
    let dlna = {
        let roots = st
            .settings
            .get_path("dlna_roots")
            .and_then(|v| v.as_array().cloned())
            .unwrap_or_default();
        let s = st.dlna.status(
            roots
                .iter()
                .filter_map(|x| x.as_str().map(String::from))
                .collect(),
        );
        let port = if s.port == 0 {
            port_setting(&st, "dlna_port", 8899)
        } else {
            s.port
        };
        json!({
            "running": s.running,
            "starting": s.starting,
            "error": s.error,
            "port": port,
            "url": if s.running { Some(format!("http://{}:{}", crate::sysinfo::lan_ip(), port)) } else { None },
            "roots": settings.get("dlna_roots").cloned().unwrap_or(json!([])),
            "logs": st.dlna_logs.tail(200),
        })
    };
    ok(json!({
        "ok": true,
        "version": st.version,
        "dev_copy": false,
        "versionInfo": {"name": st.version, "code": 0, "channel": "dev", "dev_copy": false},
        "uptime": (st.uptime_secs() * 10.0).round() / 10.0,
        // 宿主段：端口 + 局域网地址（UI「关于」页要读）
        "host": {
            "port": st.port,
            "lan_ip": crate::sysinfo::lan_ip(),
            "started_at": st.started_at_epoch(),
        },
        "dlna": dlna,
        "update": crate::update::snapshot(),
        "gpu": crate::sysinfo::gpu_info(),
        "sys": crate::sysinfo::sys_info(),
        "settings": settings,
        "events": st.logs.tail(40),
        // 以下三项 Python 的 /api/state 里没有，但 UI 的其它面板在用；
        // 保留为额外字段，不影响契约。
        "device": st.arb.ch.snapshot(),
        "preset": st.arb.preset.state(),
        "quick": st.arb.quick.state(),
    }))
}

pub async fn get_settings(State(st): St) -> Response {
    ok(json!({"ok": true, "settings": st.settings.get()}))
}

pub async fn post_settings(State(st): St, Json(body): Json<Value>) -> Response {
    let mut patch = body.get("settings").cloned().unwrap_or(body);
    // video_link 写盘前夹紧（Python `save_settings` → `_clamp_video_link`）：
    // 非法值不能进设置文件，否则下次启动仍会拿坏值去算 span。
    if let Some(vl) = patch.get("video_link").cloned() {
        if let Some(m) = patch.as_object_mut() {
            m.insert("video_link".into(), crate::state::clamp_video_link(&vl));
        }
    }
    // 开机自启的存储在 HKCU Run 键，不在设置文件里（Python `save_settings:591-603`）。
    // 写注册表失败必须如实返回错误，不能假装保存成功。
    if let Some(on) = patch.get("launch_on_boot").and_then(|v| v.as_bool()) {
        if let Err(e) = crate::autostart::set_launch_on_boot(on) {
            st.logs.error(format!("开机自启设置失败：{e}"));
            return bad(format!("开机自启设置失败：{e}"));
        }
        st.logs.info(format!(
            "开机自动启动：{}",
            if on { "已开启" } else { "已关闭" }
        ));
        // 以注册表真值回填（Windows 侧可能规范化过值）
        if let Some(m) = patch.as_object_mut() {
            m.insert(
                "launch_on_boot".into(),
                json!(crate::autostart::enabled()),
            );
        }
    }
    match st.settings.patch(&patch) {
        Ok(full) => {
            apply_device_settings(&st.settings, &st.arb);
            // 行程/限速改了要立刻下发（Python `_apply_device_settings` 里的 apply_limits）；
            // 未连接时只是返回 false，不影响保存。
            if patch.get("video_link").is_some() {
                let _ = st.arb.ch.apply_limits().await;
            }
            st.logs.info("设置已保存");
            ok(json!({"ok": true, "settings": full}))
        }
        Err(e) => bad(format!("保存失败：{e}")),
    }
}

pub async fn logs(State(st): St, Query(q): Query<HashMap<String, String>>) -> Response {
    let limit = q
        .get("limit")
        .and_then(|v| v.parse::<usize>().ok())
        .unwrap_or(300)
        .min(2000);
    ok(json!({"ok": true, "logs": st.logs.tail(limit)}))
}

// ---------------------------------------------------------------- 设备

pub async fn device_state(State(st): St) -> Response {
    st.arb.ch.sync_connected();
    let mut v = serde_json::to_value(st.arb.ch.snapshot()).unwrap_or(json!({}));
    if let Some(o) = v.as_object_mut() {
        let m = st.arb.ch.motion();
        o.insert("range".into(), json!([m.range_lo, m.range_hi]));
        o.insert("max_speed".into(), json!(m.max_speed));
        o.insert("reversed".into(), json!(m.reversed));
        o.insert("a10_mode".into(), json!(st.arb.ch.mode_override()));
        o.insert("sync".into(), serde_json::to_value(st.arb.sync.state()).unwrap_or(json!({})));
        o.insert("preset".into(), serde_json::to_value(st.arb.preset.state()).unwrap_or(json!({})));
        o.insert("quick".into(), serde_json::to_value(st.arb.quick.state()).unwrap_or(json!({})));
        // Python: st["available"] = _bleak_ok() —— BLE 栈是否可用
        o.insert("available".into(), json!(cfg!(feature = "ble")));
    }
    ok(json!({"ok": true, "device": v}))
}

pub async fn device_scan(State(st): St) -> Response {
    let _ = &st;
    #[cfg(feature = "ble")]
    {
        // 蓝牙故障（适配器不可用/扫描启动失败）与"范围内没有设备"必须可区分，
        // 否则用户只会对着"未找到设备"反复重试
        let resp = match
            nexus_device::ble::BleTransport::scan(std::time::Duration::from_secs(10), true)
                .await
        {
            Ok(found) => json!({"ok": true, "devices": found}),
            Err(e) => json!({"ok": true, "devices": [], "scan_error": e}),
        };
        ok(resp)
    }
    #[cfg(not(feature = "ble"))]
    {
        bad("本构建未启用 BLE（用 --features ble 重新编译）")
    }
}

pub async fn device_connect(State(st): St, Json(body): Json<Value>) -> Response {
    let addr = body.get("address").and_then(|v| v.as_str()).unwrap_or("");
    if addr.is_empty() {
        return bad("缺少 address");
    }
    let toy = body.get("toy").and_then(|v| v.as_str());
    #[cfg(feature = "ble")]
    {
        match nexus_device::ble::BleTransport::connect(addr, toy, &st.arb.ch).await {
            Ok(_) => {
                st.logs.info(format!("已连接设备 {addr}"));
                ok(json!({"ok": true, "state": st.arb.ch.snapshot()}))
            }
            Err(e) => {
                st.logs.error(format!("连接失败：{e}"));
                ok(json!({"ok": false, "error": e}))
            }
        }
    }
    #[cfg(not(feature = "ble"))]
    {
        let _ = (toy, &st);
        bad("本构建未启用 BLE（用 --features ble 重新编译）")
    }
}

pub async fn device_disconnect(State(st): St) -> Response {
    st.arb.stop_all();
    st.arb.ch.cleanup();
    st.logs.info("设备已断开");
    ok(json!({"ok": true, "state": st.arb.ch.snapshot()}))
}

pub async fn device_move(State(st): St, Json(body): Json<Value>) -> Response {
    // 逐行对齐 Python：/api/device/move 读的是 **percent**（前端发的也是 percent），
    // 我之前读 pos，结果无论点哪个百分比都走到 50%。
    let pos = body
        .get("percent")
        .or_else(|| body.get("pos"))
        .and_then(|v| v.as_f64())
        .unwrap_or(50.0);
    let speed = body.get("speed").and_then(|v| v.as_i64()).map(|v| v as i32);
    let ok_ = st.arb.ch.move_to(pos, speed, false).await;
    ok(json!({"ok": ok_}))
}

pub async fn device_limit(State(st): St, Json(body): Json<Value>) -> Response {
    let lo = body.get("min").and_then(|v| v.as_i64()).unwrap_or(0) as i32;
    let hi = body.get("max").and_then(|v| v.as_i64()).unwrap_or(100) as i32;
    let sp = body.get("speed").and_then(|v| v.as_i64()).unwrap_or(500) as i32;
    // Python `/api/device/limit` 只发临时限位帧，**不改**本地 motion：
    // motion 来自设置页的 video_link，由 apply_device_settings 统一注入。
    let r = st.arb.ch.set_limit(lo, hi, sp).await;
    ok(json!({"ok": r}))
}

pub async fn device_mode(State(st): St, Json(body): Json<Value>) -> Response {
    // Python 路由读 `a10`，前端设置页用 `a10_mode`：两者都接受。
    let m = body
        .get("a10_mode")
        .or_else(|| body.get("a10"))
        .and_then(|v| v.as_i64())
        .unwrap_or(0) as i32;
    let r = st.arb.ch.set_mode(m).await;
    ok(json!({"ok": r, "a10_mode": m}))
}

pub async fn device_refresh(State(st): St) -> Response {
    let r = st.arb.ch.refresh_info().await;
    ok(json!({"ok": r, "info": st.arb.ch.snapshot().info}))
}

// ---------------------------------------------------------------- 同步

pub async fn get_sync(State(st): St) -> Response {
    ok(json!({"ok": true, "sync": st.arb.sync.state()}))
}

pub async fn sync_start(State(st): St, Json(body): Json<Value>) -> Response {
    let path = body.get("path").and_then(|v| v.as_str()).unwrap_or("");
    if path.is_empty() {
        return bad("缺少 path");
    }
    if !st.arb.ch.snapshot().connected {
        return ok(json!({"ok": false, "error": "设备未连接", "no_device": true}));
    }
    let r = st.arb.start_script(path);
    ok(serde_json::to_value(r).unwrap_or(json!({"ok": false})))
}


pub async fn sync_tick(State(st): St, Json(body): Json<Value>) -> Response {
    let t = body.get("t").and_then(|v| v.as_f64()).unwrap_or(0.0);
    let rate = body.get("rate").and_then(|v| v.as_f64()).unwrap_or(1.0);
    let sent_before = st.arb.sync.sent();
    st.arb.sync.apply(t, rate).await;
    let sync = st.arb.sync.state();
    // 诊断字段：设备不动时能一眼看出是哪一环（动作表/越界/已发送）。
    // 前端只消费 ok/seek_to，多余字段无副作用。
    ok(json!({
        "ok": true,
        "seek_to": st.arb.sync.take_seek(),
        "t": t,
        "active": sync.active,
        "actions": sync.actions,
        "sent": sync.sent,
        "sent_delta": sync.sent.saturating_sub(sent_before),
    }))
}

pub async fn sync_delay(State(st): St, Json(body): Json<Value>) -> Response {
    let ms = body.get("ms").and_then(|v| v.as_f64()).unwrap_or(0.0);
    st.arb.sync.set_delay_ms(ms);
    ok(json!({"ok": true, "delay_ms": ms}))
}

pub async fn sync_stop(State(st): St) -> Response {
    st.arb.sync.stop();
    ok(json!({"ok": true}))
}

// ---------------------------------------------------------------- 快捷 / 预设

pub async fn post_quick(State(st): St, Json(body): Json<Value>) -> Response {
    let kind = body.get("kind").and_then(|v| v.as_str()).unwrap_or("");
    let on = body.get("on").and_then(|v| v.as_bool()).unwrap_or(false);
    let res = match kind {
        "stop" => {
            let was = !st.arb.ch.allow_move();
            if on {
                // 急停 = 四个会话全部停止本身（I6），解除后不自动恢复
                st.arb.stop_all();
            }
            let r = st.arb.quick.set_stop(on);
            if was && !on {
                st.arb.sync.reset_last_index(); // 手机端：急停→继续 强制重发当前段
            }
            r
        }
        "orgasm" if on => st.arb.start_orgasm(),
        "slow" if on => st.arb.start_slow(),
        "orgasm" => st.arb.quick.stop_orgasm(),
        "slow" => st.arb.quick.stop_slow(),
        "pause" => st.arb.quick.pause_for_player(),
        "resume" => {
            if st.arb.preset.is_playing() {
                // 预设在播：丢弃恢复旗标，不让暂停过的爆发/缓动复活抢设备
                st.arb.quick.discard_resume()
            } else {
                let (want_o, want_s) = st.arb.quick.take_resume_flags();
                if want_o {
                    st.arb.start_orgasm()
                } else if want_s {
                    st.arb.start_slow()
                } else {
                    st.arb.quick.state()
                }
            }
        }
        _ => return bad("未知快捷动作"),
    };
    ok(json!({"ok": true, "quick": res}))
}

pub async fn get_quick(State(st): St) -> Response {
    ok(json!({"ok": true, "quick": st.arb.quick.state()}))
}

pub async fn post_preset(State(st): St, Json(body): Json<Value>) -> Response {
    let act = body.get("action").and_then(|v| v.as_str()).unwrap_or("");
    match act {
        "select" => {
            let id = body.get("id").and_then(|v| v.as_str());
            match st.arb.preset.select(id) {
                Ok(s) => ok(json!({"ok": true, "preset": s})),
                Err(e) => ok(json!({"ok": false, "error": e})),
            }
        }
        "play" | "start" => match st.arb.start_preset() {
            Ok(s) => ok(json!({"ok": true, "preset": s})),
            Err(e) => ok(json!({"ok": false, "error": e})),
        },
        "pause" | "stop" => ok(json!({"ok": true, "preset": st.arb.preset.stop()})),
        "toggle_play" => match st.arb.toggle_preset() {
            Ok(s) => ok(json!({"ok": true, "preset": s})),
            Err(e) => ok(json!({"ok": false, "error": e})),
        },
        "random" => ok(json!({"ok": true, "preset": st.arb.preset.toggle_random()})),
        "boost" => {
            let s = st.arb.preset.toggle_boost();
            // 只有取消（恢复原速）才落盘 —— 激活时不得把临时的 500 持久化
            if !s.boost {
                let _ = st
                    .settings
                    .patch(&json!({"device": {"preset_speed": s.speed}}));
            }
            ok(json!({"ok": true, "preset": s}))
        }
        "speed" => {
            let v = body.get("speed").and_then(|v| v.as_i64()).unwrap_or(100) as i32;
            let s = st.arb.preset.set_speed(v);
            let _ = st
                .settings
                .patch(&json!({"device": {"preset_speed": s.speed}}));
            ok(json!({"ok": true, "preset": s}))
        }
        _ => bad("未知预设动作"),
    }
}

/// `/api/win/show`：重复启动/托盘入口唤起已有窗口。
pub async fn win_show() -> Response {
    #[cfg(windows)]
    crate::post_window_cmd(crate::WinCmd::Show);
    ok(json!({"ok": true}))
}

pub async fn get_preset(State(st): St) -> Response {
    ok(json!({
        "ok": true,
        "preset": st.arb.preset.state(),
        "presets": st.arb.preset.presets().iter().map(|p| json!({
            "id": p.id, "name": p.name, "segments": p.segments, "keyframes": p.keyframes
        })).collect::<Vec<_>>()
    }))
}

// ---------------------------------------------------------------- 未移植子系统

pub async fn dlna_state(State(st): St) -> Response {
    let roots = st
        .settings
        .get_path("dlna_roots")
        .and_then(|v| v.as_array().cloned())
        .map(|a| {
            a.iter()
                .filter_map(|x| x.as_str().map(|s| s.to_string()))
                .collect::<Vec<_>>()
        })
        .unwrap_or_default();
    let s = st.dlna.status(roots);
    ok(json!({
        "ok": true,
        "dlna": {
            "running": s.running, "starting": s.starting, "error": s.error,
            "port": if s.port == 0 { port_setting(&st, "dlna_port", 8899) } else { s.port },
            "url": s.url, "roots": s.roots,
        }
    }))
}

pub async fn dlna_start(State(st): St) -> Response {
    let port = port_setting(&st, "dlna_port", 8899);
    let roots: Vec<String> = st
        .settings
        .get_path("dlna_roots")
        .and_then(|v| v.as_array().cloned())
        .map(|a| a.iter().filter_map(|x| x.as_str().map(|s| s.to_string())).collect())
        .unwrap_or_default();
    match st.dlna.start(port, roots).await {
        Ok(url) => {
            st.logs.info(format!("DLNA 已启动：{url}"));
            st.dlna_logs.info(format!("服务已启动 http://{url}"));
            ok(json!({"ok": true, "url": url, "port": port}))
        }
        Err(e) => {
            st.logs.error(format!("DLNA 启动失败：{e}"));
            st.dlna_logs.error(format!("启动失败：{e}"));
            ok(json!({"ok": false, "error": e}))
        }
    }
}

pub async fn dlna_stop(State(st): St) -> Response {
    st.dlna.stop();
    st.logs.info("DLNA 已停止");
    st.dlna_logs.info("服务已停止");
    ok(json!({"ok": true}))
}

pub async fn dlna_roots(State(st): St, Json(body): Json<Value>) -> Response {
    // 对齐 Python：逐个 norm_path 规整（去引号/空白）并丢掉空项，
    // 否则粘进来的引号会被当成路径的一部分存下去，目录永远不存在。
    let roots = match body.get("roots").and_then(|v| v.as_array()) {
        Some(arr) => json!(arr
            .iter()
            .map(|x| crate::extras::norm_path(x.as_str().unwrap_or("")))
            .filter(|s| !s.is_empty())
            .collect::<Vec<_>>()),
        None => json!([]),
    };
    // 契约回归修复：Python 版会校验路径存在并回 missing/need_restart/restart_hint，
    // 前端三段提示依赖这些字段；缺了它们错路径也报"已添加"、DLNA 运行中
    // 加根也不提示"需重启才生效"。
    let empty: Vec<Value> = Vec::new();
    let items = roots.as_array().unwrap_or(&empty);
    // is_dir 是同步文件系统探测（用户粘进来的 UNC 路径可卡到 SMB 超时）：
    // 整段放 blocking，别占 tokio worker（同文件 937-940 的约定）
    let items2: Vec<String> = items.iter().filter_map(|x| x.as_str().map(String::from)).collect();
    let missing: Vec<String> = tokio::task::spawn_blocking(move || {
        items2
            .iter()
            .filter(|s| !std::path::Path::new(s).is_dir())
            .cloned()
            .collect()
    })
    .await
    .unwrap_or_default();
    let dlna_running = st.dlna.status(Vec::new()).running;
    let need_restart = dlna_running && !items.is_empty();
    match st.settings.patch(&json!({"dlna_roots": roots})) {
        Ok(_) => ok(json!({
            "ok": true,
            "roots": roots,
            "missing": missing,
            "need_restart": need_restart,
            "restart_hint": if need_restart {
                "DLNA 正在运行：新加的目录要重启 DLNA 后才会出现在设备列表里".to_string()
            } else {
                String::new()
            },
        })),
        Err(e) => bad(format!("保存失败：{e}")),
    }
}


// ---------------------------------------------------------------- 媒体库

pub async fn library_state(State(st): St) -> Response {
    let (scanning, progress, last_scan, count) = st.library.state();
    let roots = st
        .settings
        .get_path("library_roots")
        .and_then(|v| v.as_array().cloned())
        .unwrap_or_default();
    ok(json!({
        "ok": true,
        "roots": roots,
        "scanning": scanning,
        "progress": progress,
        "last_scan": last_scan,
        "count": count,
    }))
}

pub async fn library_rescan(State(st): St, Json(body): Json<Value>) -> Response {
    let roots: Vec<String> = body
        .get("roots")
        .and_then(|v| v.as_array().cloned())
        .map(|a| a.iter().filter_map(|x| x.as_str().map(|s| s.to_string())).collect())
        .unwrap_or_else(|| {
            st.settings
                .get_path("library_roots")
                .and_then(|v| v.as_array().cloned())
                .map(|a| a.iter().filter_map(|x| x.as_str().map(|s| s.to_string())).collect())
                .unwrap_or_default()
        });
    if roots.is_empty() {
        return bad("没有配置媒体库根目录");
    }
    let lib = Arc::clone(&st.library);
    let logs = Arc::clone(&st.logs);
    tokio::spawn(async move {
        match lib.rescan(roots).await {
            Ok(r) => logs.info(format!(
                "媒体库扫描完成：{} 个文件 / {} 张卡 / {} 个目录（{}s）",
                r.files, r.cards, r.dirs, r.sec
            )),
            Err(e) => logs.error(format!("媒体库扫描失败：{e}")),
        }
    });
    ok(json!({"ok": true, "started": true}))
}

pub async fn library_items(State(st): St) -> Response {
    let cards = st.library.cards();
    ok(json!({"ok": true, "cards": cards, "count": cards.len()}))
}

pub async fn library_progress(State(st): St, Json(body): Json<Value>) -> Response {
    let path = body.get("path").and_then(|v| v.as_str()).unwrap_or("");
    if path.is_empty() {
        return bad("缺少 path");
    }
    let pos = body.get("pos").and_then(|v| v.as_f64()).unwrap_or(0.0);
    let dur = body.get("dur").and_then(|v| v.as_f64()).unwrap_or(0.0);
    st.library.set_progress(path, pos, dur);
    ok(json!({"ok": true}))
}

pub async fn library_thumb(
    State(st): St,
    Query(q): Query<HashMap<String, String>>,
) -> Response {
    let name = q.get("name").cloned().unwrap_or_default();
    // 与 stream/script 同口径：名字必须命中索引里已知的缩略图，
    // 不给 thumb_path 之外的任何路径探测空间
    let known = st.library.cards().iter().any(|c| {
        c.cover == name || c.parts.iter().any(|p| p.thumb == name)
    });
    if !known {
        return (StatusCode::NOT_FOUND, Json(json!({"ok": false, "error": "缩略图不存在"}))).into_response();
    }
    match st.library.thumb_path(&name) {
        Some(p) => match tokio::fs::read(&p).await {
            Ok(bytes) => (
                StatusCode::OK,
                [(axum::http::header::CONTENT_TYPE, "image/jpeg")],
                bytes,
            )
                .into_response(),
            Err(_) => (StatusCode::NOT_FOUND, Json(json!({"ok": false, "error": "缩略图不存在"}))).into_response(),
        },
        None => (StatusCode::NOT_FOUND, Json(json!({"ok": false, "error": "缩略图不存在"}))).into_response(),
    }
}

/// 读取端口设置并做范围校验：`as u16` 静默截断会把 70000 变成 4464，
/// DLNA 起在错端口而 UI 还显示 70000（错误结果）。
fn port_setting(st: &AppState, key: &str, default: u16) -> u16 {
    let v = st.settings.get_i64(key).unwrap_or(default as i64);
    if (1..=65535).contains(&v) {
        v as u16
    } else {
        default
    }
}

/// 允许访问的媒体路径：必须落在 `library_roots` / `dlna_roots` / `video_folder` /
/// `script_folder` 之一之下。
///
/// 逐行对齐 `host_server.py` 的 `/api/library/stream`：
/// **判据是"路径在根之下"，不是"文件已被扫描进卡片"**。
/// 我原来按卡片判，导致刚添加目录、还没扫描完成的文件一律打不开。
///
/// canonicalize 是同步文件系统 IO：/api/library/stream 是播放 Range 热路径，
/// 网络盘（UNC）上一个 canonicalize 可达秒级，必须放阻塞线程池
/// （同文件 browse 端点的既有先例）。
async fn allowed_media_path(st: &AppState, p: &std::path::Path) -> bool {
    let roots: Vec<String> = {
        let mut roots: Vec<String> = Vec::new();
        for key in ["library_roots", "dlna_roots"] {
            if let Some(a) = st.settings.get_path(key).and_then(|v| v.as_array().cloned()) {
                roots.extend(a.iter().filter_map(|x| x.as_str().map(String::from)));
            }
        }
        for key in ["video_folder", "script_folder"] {
            if let Some(s) = st.settings.get_str(key) {
                if !s.is_empty() {
                    roots.push(s);
                }
            }
        }
        roots
    };
    let target = p.to_path_buf();
    tokio::task::spawn_blocking(move || {
        let Ok(abs) = target.canonicalize() else {
            return false;
        };
        roots.iter().any(|r| {
            std::path::Path::new(r)
                .canonicalize()
                .map(|rr| abs == rr || abs.starts_with(&rr))
                .unwrap_or(false)
        })
    })
    .await
    .unwrap_or(false)
}

/// /api/library/stream?path=...：内置播放器的视频源，支持 Range。
///
/// 错误一律回 **JSON**：前端对每个响应都做 JSON 解析，回纯文本会炸成
/// `SyntaxError: ... is not valid JSON`（用户实际看到的报错）。
pub async fn library_stream(
    State(st): St,
    Query(q): Query<HashMap<String, String>>,
    headers: axum::http::HeaderMap,
) -> Response {
    let path = q.get("path").cloned().unwrap_or_default();
    let p = std::path::PathBuf::from(&path);
    if path.is_empty() || !p.is_file() {
        return (StatusCode::NOT_FOUND, Json(json!({"ok": false, "error": "文件不存在"}))).into_response();
    }
    if !allowed_media_path(&st, &p).await {
        return (
            StatusCode::FORBIDDEN,
            Json(json!({"ok": false, "error": "这个文件不在媒体库或 DLNA 目录里"})),
        )
            .into_response();
    }
    let total = match tokio::fs::metadata(&p).await {
        Ok(m) if m.is_file() => m.len(),
        _ => {
            return (StatusCode::NOT_FOUND, Json(json!({"ok": false, "error": "文件不存在"})))
                .into_response()
        }
    };
    let rng = match nexus_dlna::library::parse_range_header(
        headers.get(axum::http::header::RANGE).and_then(|v| v.to_str().ok()),
        total,
    ) {
        Ok(r) => r,
        Err(()) => {
            return (
                StatusCode::RANGE_NOT_SATISFIABLE,
                [(axum::http::header::CONTENT_RANGE, format!("bytes */{total}"))],
                "",
            )
                .into_response();
        }
    };
    let (start, end) = rng.unwrap_or((0, total.saturating_sub(1)));
    let length = end.saturating_sub(start) + 1;
    let mut f = match tokio::fs::File::open(&p).await {
        Ok(f) => f,
        Err(e) => {
            return (
                StatusCode::NOT_FOUND,
                Json(json!({"ok": false, "error": e.to_string()})),
            )
                .into_response()
        }
    };
    use tokio::io::AsyncSeekExt as _;
    if start > 0 && f.seek(std::io::SeekFrom::Start(start)).await.is_err() {
        return (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(json!({"ok": false, "error": "定位失败"})),
        )
            .into_response();
    }
    let status = if rng.is_some() {
        StatusCode::PARTIAL_CONTENT
    } else {
        StatusCode::OK
    };
    let mut h = axum::http::HeaderMap::new();
    h.insert(
        axum::http::header::CONTENT_TYPE,
        axum::http::HeaderValue::from_static(nexus_dlna::library::mime_for(&p)),
    );
    h.insert(axum::http::header::ACCEPT_RANGES, axum::http::HeaderValue::from_static("bytes"));
    h.insert(axum::http::header::CONTENT_LENGTH, axum::http::HeaderValue::from(length));
    if rng.is_some() {
        if let Ok(v) = axum::http::HeaderValue::from_str(&format!("bytes {start}-{end}/{total}")) {
            h.insert(axum::http::header::CONTENT_RANGE, v);
        }
    }
    let limited = tokio::io::AsyncReadExt::take(f, length);
    (
        status,
        h,
        axum::body::Body::from_stream(tokio_util::io::ReaderStream::new(limited)),
    )
        .into_response()
}

/// /api/library/script?path=...：取视频配套的 .funscript 并**归一化**成动作数组。
///
/// 对齐 `host_server.py`：`{ok:true, actions:[[at,pos],...]}`（按 at 排序）。
/// 两种历史格式都收（字典 `{at,pos}` 与数组 `[ms,pos]`）——
/// 我原来直接把文件原文吐出去，前端读 `r.actions` 永远是 undefined。
pub async fn library_script(
    State(st): St,
    Query(q): Query<HashMap<String, String>>,
) -> Response {
    let path = q.get("path").cloned().unwrap_or_default();
    let p = std::path::PathBuf::from(&path);
    // Path::with_suffix(".funscript")：把最后一个扩展名换掉
    let fs = p.with_extension("funscript");
    if path.is_empty() || !p.is_file() || !fs.is_file() {
        return ok(json!({"ok": false, "error": "no script"}));
    }
    // 与 /api/library/stream 同一口径：能播的视频才允许读它的脚本
    // （stream 本身有 allowed_media_path，这里补齐消除口径差；POST 手选
    // 任意脚本不在此限——那是显式的用户动作）
    if !allowed_media_path(&st, &p).await {
        return (
            StatusCode::FORBIDDEN,
            Json(json!({"ok": false, "error": "这个文件不在媒体库或 DLNA 目录里"})),
        )
            .into_response();
    }
    match read_script_actions(&fs).await {
        Ok(acts) => ok(json!({"ok": true, "actions": acts})),
        Err(e) => ok(json!({"ok": false, "error": e})),
    }
}

/// `POST /api/library/script`：手动选择任意 `.funscript`。
///
/// 既加载到 SyncEngine（设备跟随），也把动作数组回给前端画热力图。
pub async fn manual_script(State(st): St, Json(body): Json<Value>) -> Response {
    let video = body.get("video").and_then(|v| v.as_str()).unwrap_or("");
    let script = body.get("script").and_then(|v| v.as_str()).unwrap_or("");
    if script.is_empty() {
        return bad("缺少 script");
    }
    let p = std::path::PathBuf::from(script);
    let is_fs = p
        .extension()
        .map(|e| e.eq_ignore_ascii_case("funscript"))
        .unwrap_or(false);
    if !is_fs || !p.is_file() {
        return ok(json!({"ok": false, "error": "请选择一个存在的 .funscript 文件"}));
    }
    let acts = match read_script_actions(&p).await {
        Ok(a) => a,
        Err(e) => return ok(json!({"ok": false, "error": e})),
    };
    let r = st.arb.start_script_file(&p);
    if !r.ok {
        return ok(json!({"ok": false, "error": r.error.unwrap_or_default()}));
    }
    ok(json!({
        "ok": true,
        "script": script,
        "video": video,
        "actions": acts,
        "count": acts.len(),
    }))
}

async fn read_script_actions(path: &std::path::Path) -> Result<Vec<(i64, i64)>, String> {
    let text = tokio::fs::read_to_string(path)
        .await
        .map_err(|e| e.to_string())?;
    let data: Value = serde_json::from_str(&text).map_err(|e| format!("{e}"))?;
    let mut acts: Vec<(i64, i64)> = Vec::new();
    if let Some(arr) = data.get("actions").and_then(|v| v.as_array()) {
        for a in arr {
            if let Some(o) = a.as_object() {
                let at = o.get("at").and_then(|v| v.as_f64()).unwrap_or(0.0) as i64;
                let pos = o.get("pos").and_then(|v| v.as_f64()).unwrap_or(0.0) as i64;
                acts.push((at, pos));
            } else if let Some(t) = a.as_array() {
                if t.len() >= 2 {
                    let at = t[0].as_f64().unwrap_or(0.0) as i64;
                    let pos = t[1].as_f64().unwrap_or(0.0) as i64;
                    acts.push((at, pos));
                }
            }
        }
    }
    acts.sort_by_key(|a| a.0);
    Ok(acts)
}


pub async fn quit(State(st): St) -> Response {
    st.logs.info("收到退出请求");
    let st2 = Arc::clone(&st);
    tokio::spawn(async move {
        // 等响应先回到页面，再做可能耗时的清理
        tokio::time::sleep(std::time::Duration::from_millis(120)).await;
        crate::shutdown_services_async(&st2).await;
        std::process::exit(0);
    });
    ok(json!({"ok": true}))
}
