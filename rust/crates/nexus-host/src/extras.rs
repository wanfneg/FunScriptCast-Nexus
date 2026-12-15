//! 补齐前端在用、但之前没接的接口。
//!
//! ⚠ **返回结构必须逐字对齐 Python 版**（`host_server.py`）+ 前端消费点
//! （`ui-legacy/app.js`）。我第一版是照自己想法编的字段名，结果：
//! `/api/library/browse` 回 `items` 而前端读 `dirs`/`videos` ⇒ 媒体目录永远空
//! （用户实测"不能添加媒体目录"）。这类错误编译期完全看不出来。
//!
//! 每个函数上方都注明"谁在读它、读哪些字段"。

use std::collections::HashMap;
use std::path::{Path, PathBuf};

use axum::extract::{Query, State};
use axum::response::{IntoResponse, Response};
use axum::Json;
use serde_json::{json, Value};

use crate::state::AppState;

type St = State<std::sync::Arc<AppState>>;

fn ok(v: Value) -> Response {
    Json(v).into_response()
}

/// 媒体库认的视频扩展名（与 Python /api/library/browse 的判据同一组）。
const VIDEO_EXTS: &[&str] = &["mp4", "mkv", "wmv", "avi", "mov", "webm", "m2ts", "ts"];

fn is_video(name: &str) -> bool {
    Path::new(name)
        .extension()
        .and_then(|x| x.to_str())
        .map(|e| VIDEO_EXTS.contains(&e.to_ascii_lowercase().as_str()))
        .unwrap_or(false)
}

/// 规整用户输入的路径 —— 逐行对齐 `host_server.py` 的 `norm_path()`。
///
/// **必须做**：用户习惯把带空格的路径连引号一起粘进来（`"D:\my folder"`），
/// 不处理就会把引号**当成文件名的一部分**存下来——那个路径永远不存在，
/// DLNA 列不出任何东西（头显里"目录为空"），界面上却显示"已启用"，
/// 完全给不出线索。顺带处理中文输入法的全角引号与前后空白。
pub fn norm_path(v: &str) -> String {
    let mut s = v.trim().to_string();
    loop {
        let cs: Vec<char> = s.chars().collect();
        if cs.len() < 2 {
            break;
        }
        let first = cs[0];
        let last = cs[cs.len() - 1];
        let quotes = ['"', '\'', '“', '”', '‘', '’'];
        if quotes.contains(&first) && quotes.contains(&last) {
            s = cs[1..cs.len() - 1].iter().collect::<String>().trim().to_string();
        } else {
            break;
        }
    }
    s
}

fn library_roots(st: &AppState) -> Vec<String> {
    st.settings
        .get_path("library_roots")
        .and_then(|v| v.as_array().cloned())
        .map(|a| a.iter().filter_map(|x| x.as_str().map(String::from)).collect())
        .unwrap_or_default()
}

// ---------------------------------------------------------------- 媒体库浏览

/// `GET /api/library/browse?path=`
///
/// **消费点**：`app.js renderBrowse(data)` 读 `data.dirs[{name,path}]` 与
/// `data.videos[{name,path,has_funscript,has_srt,dur,thumb,pos}]`。
/// 返回 `items` 之类别的字段名 = 界面永远空白。
pub async fn library_browse(State(st): St, Query(q): Query<HashMap<String, String>>) -> Response {
    // 目录遍历（尤其网络盘）是同步 IO：放阻塞线程池
    let want = q.get("path").cloned().unwrap_or_default();
    let st2 = std::sync::Arc::clone(&st);
    match tokio::task::spawn_blocking(move || browse_blocking(&st2, want)).await {
        Ok(v) => return ok(v),
        Err(e) => return ok(json!({"ok": false, "error": format!("任务失败：{e}")})),
    }
}

/// 去掉 Windows 长路径前缀（`\\?\` / `\\?\UNC\`）。
///
/// `canonicalize` 会给路径加这个前缀；直接回给前端会显示成 `\\?\E:\...`，
/// 媒体库卡片按路径匹配也会失败（缩略图/进度丢失）。
fn strip_verbatim(p: &Path) -> PathBuf {
    let s = p.to_string_lossy();
    if let Some(rest) = s.strip_prefix(r"\\?\UNC\") {
        PathBuf::from(format!(r"\\{rest}"))
    } else if let Some(rest) = s.strip_prefix(r"\\?\") {
        PathBuf::from(rest)
    } else {
        p.to_path_buf()
    }
}

fn browse_blocking(st: &AppState, want: String) -> Value {
    let roots = library_roots(&st);

    // 空路径 = 根列表（只列真实存在的根）
    if want.is_empty() {
        let dirs: Vec<Value> = roots
            .iter()
            .filter(|r| Path::new(r).is_dir())
            .map(|r| {
                let name = Path::new(r)
                    .file_name()
                    .map(|x| x.to_string_lossy().to_string())
                    .unwrap_or_else(|| r.clone());
                json!({"name": name, "path": r})
            })
            .collect();
        return json!({"ok": true, "path": "", "dirs": dirs, "videos": []});
    }

    // 路径必须在某个根之下（折叠 .. 后判断，防"过校验落别处"）
    let want_real = match Path::new(&want).canonicalize() {
        Ok(p) => p,
        Err(e) => return json!({"ok": false, "error": format!("目录不存在：{e}")}),
    };
    let inside = roots.iter().any(|r| {
        Path::new(r)
            .canonicalize()
            .map(|rr| want_real == rr || want_real.starts_with(&rr))
            .unwrap_or(false)
    });
    if !inside {
        return json!({"ok": false, "error": "路径不在媒体库目录内"});
    }

    let rd = match std::fs::read_dir(strip_verbatim(&want_real)) {
        Ok(x) => x,
        Err(e) => return json!({"ok": false, "error": e.to_string()}),
    };

    let cards = st.library.cards();
    let mut dirs: Vec<Value> = Vec::new();
    let mut videos: Vec<Value> = Vec::new();
    for e in rd.flatten() {
        let name = e.file_name().to_string_lossy().to_string();
        // 与 Python 一致：跳过隐藏项与系统项
        if name.starts_with('.') || name.starts_with('$') {
            continue;
        }
        let p = e.path();
        let path_str = p.to_string_lossy().to_string();
        if p.is_dir() {
            dirs.push(json!({"name": name, "path": path_str}));
            continue;
        }
        if !is_video(&name) {
            continue;
        }
        // 同名 .funscript / .srt 判定（去掉最后一个扩展名）
        let stem = path_str.rsplit_once('.').map(|(a, _)| a).unwrap_or(&path_str);
        let has_funscript = Path::new(&format!("{stem}.funscript")).is_file();
        let has_srt = Path::new(&format!("{stem}.srt")).is_file();
        // 时长/进度/缩略图来自媒体库卡片（没扫过就是 0/空）
        let card = cards.iter().find(|c| c.paths.iter().any(|x| x == &path_str));
        let dur = card.map(|c| c.total_sec).unwrap_or(0.0);
        let pos = card
            .and_then(|c| c.progress.as_ref().map(|p| p.pos))
            .unwrap_or(0.0);
        let thumb = st.library.thumb_for(&path_str);
        videos.push(json!({
            "name": name,
            "path": path_str,
            "has_funscript": has_funscript,
            "has_srt": has_srt,
            "dur": dur,
            "thumb": thumb,
            "pos": pos,
        }));
    }
    dirs.sort_by_key(|v| v["name"].as_str().unwrap_or("").to_lowercase());
    videos.sort_by_key(|v| v["name"].as_str().unwrap_or("").to_lowercase());
    json!({"ok": true, "path": want, "dirs": dirs, "videos": videos})
}


// ---------------------------------------------------------------- 设备设置

/// `POST /api/device/settings` —— 设备段设置合并进 settings.device。
pub async fn device_settings(State(st): St, Json(body): Json<Value>) -> Response {
    let mut dev = st.settings.get_path("device").unwrap_or_else(|| json!({}));
    if !dev.is_object() {
        dev = json!({});
    }
    if let Some(obj) = body.as_object() {
        for (k, v) in obj {
            if v.is_null() {
                continue;
            }
            // 子对象深合并（orgasm/slow 是 {速度: 值} 的字典）
            if let Some(slot) = dev.get_mut(k) {
                if slot.is_object() && v.is_object() {
                    if let (Some(a), Some(b)) = (slot.as_object_mut(), v.as_object()) {
                        for (kk, vv) in b {
                            if !vv.is_null() {
                                a.insert(kk.clone(), vv.clone());
                            }
                        }
                    }
                    continue;
                }
            }
            if let Some(m) = dev.as_object_mut() {
                m.insert(k.clone(), v.clone());
            }
        }
    }
    match st.settings.patch(&json!({"device": dev})) {
        Ok(_) => {
            // 保存即生效：重算通道行程/快捷动作/同步参数（Python `_apply_device_settings()`）
            crate::state::apply_device_settings(&st.settings, &st.arb);
            // 立即下发（对齐 Python `host_server.py:3467-3474`）：
            // 只在请求里**显式**带了开关时发，避免普通保存（如预设速度）也重启设备。
            if let Some(a10) = body.get("a10_mode").and_then(|v| v.as_i64()) {
                let _ = st.arb.ch.set_mode(a10 as i32).await;
            }
            if let Some(oc) = body.get("oc_mode").and_then(|v| v.as_bool()) {
                let _ = st.arb.ch.set_oc_mode(oc).await;
            }
            // 行程/限速可能随保存变化：未连接时 apply_limits 只返回 false，不阻塞
            let _ = st.arb.ch.apply_limits().await;
            ok(json!({"ok": true, "device": dev}))
        }
        Err(e) => ok(json!({"ok": false, "error": e.to_string()})),
    }
}


// ---------------------------------------------------------------- JS 错误上报

/// `POST /api/js-error` —— 前端未捕获异常。
///
/// 打包版是 WebView2 无控制台，前端异常此前完全不可见：一个元素缺失导致
/// bind() 中途抛错，后面的按钮全部静默失效，用户只看到"点了没反应"。
pub async fn js_error(State(st): St, Json(body): Json<Value>) -> Response {
    let kind = body.get("kind").and_then(|v| v.as_str()).unwrap_or("error");
    let msg = body.get("message").and_then(|v| v.as_str()).unwrap_or("");
    let detail = body.get("detail").and_then(|v| v.as_str()).unwrap_or("");
    let url = body.get("url").and_then(|v| v.as_str()).unwrap_or("");
    st.logs.error(format!("前端{kind}：{msg}（{url}）"));
    if !detail.is_empty() {
        st.logs.error(format!("  详情：{}", detail.replace('\n', " | ")));
    }
    ok(json!({"ok": true}))
}


#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn video_extension_list_matches_python() {
        for n in ["a.mp4", "b.MKV", "c.webm", "d.m2ts", "e.ts"] {
            assert!(is_video(n), "{n} 应认作视频");
        }
        for n in ["a.txt", "b.funscript", "c.srt", "noext"] {
            assert!(!is_video(n), "{n} 不该认作视频");
        }
    }
}
