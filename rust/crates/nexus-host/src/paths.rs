//! 运行期路径解析（与 Python 版 `var/{data,logs,run,backup}` 布局一致）。

use std::path::{Path, PathBuf};
use std::sync::OnceLock;

static APP_DIR: OnceLock<PathBuf> = OnceLock::new();

/// 应用根目录：exe 所在目录（打包版）或仓库根（开发版）。
pub fn app_dir() -> &'static Path {
    APP_DIR.get_or_init(|| {
        if let Ok(exe) = std::env::current_exe() {
            if let Some(dir) = exe.parent() {
                return resolve_app_dir(dir);
            }
        }
        std::env::current_dir().unwrap_or_else(|_| PathBuf::from("."))
    })
}

/// 打包目录特征：带旧界面，但没有源码树（例如解压到无 vendor/var 的临时目录）。
/// 这类目录必须当场认作应用根，不能向上误找到别的仓库，也不能回落到 target/debug。
fn is_bundled_dir(dir: &Path) -> bool {
    dir.join("ui-legacy").join("index.html").is_file()
        && !dir.join("rust").join("Cargo.toml").is_file()
}

/// 开发仓库锚点：只认 rust/Cargo.toml + ui-legacy/index.html，不再依赖旧 Python 文件。
fn is_repo_root(p: &Path) -> bool {
    p.join("rust").join("Cargo.toml").is_file() && p.join("ui-legacy").join("index.html").is_file()
}

fn find_repo_root(start: &Path) -> Option<PathBuf> {
    let mut cur = Some(start);
    for _ in 0..6 {
        let p = cur?;
        if is_repo_root(p) {
            return Some(p.to_path_buf());
        }
        cur = p.parent();
    }
    None
}

/// 纯函数便于测试：自带 var/vendor 的安装目录（运行时生成）或自带旧界面的便携目录
/// 直接认作应用根；否则沿父链找开发仓库，找不到才回落到 exe 所在目录。
fn resolve_app_dir(dir: &Path) -> PathBuf {
    if dir.join("var").is_dir() || dir.join("vendor").is_dir() || is_bundled_dir(dir) {
        return dir.to_path_buf();
    }
    find_repo_root(dir).unwrap_or_else(|| dir.to_path_buf())
}

pub fn var_dir() -> PathBuf {
    app_dir().join("var")
}
pub fn data_dir() -> PathBuf {
    var_dir().join("data")
}
pub fn log_dir() -> PathBuf {
    var_dir().join("logs")
}
pub fn run_dir() -> PathBuf {
    var_dir().join("run")
}
pub fn settings_file() -> PathBuf {
    data_dir().join("integrated_settings.json")
}
pub fn host_log() -> PathBuf {
    log_dir().join("host.log")
}
pub fn presets_file() -> PathBuf {
    app_dir().join("ui-legacy").join("presets.json")
}
pub fn ui_dir() -> PathBuf {
    app_dir().join("ui-legacy")
}
pub fn web_dist() -> PathBuf {
    app_dir().join("web").join("dist")
}
pub fn ensure_dirs() -> std::io::Result<()> {
    for d in [data_dir(), log_dir(), run_dir()] {
        std::fs::create_dir_all(d)?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn temp_dir(name: &str) -> PathBuf {
        let d = std::env::temp_dir().join(format!("nexus-paths-{name}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&d);
        std::fs::create_dir_all(&d).unwrap();
        d
    }

    #[test]
    fn bundled_dir_without_vendor_or_var_resolves_to_itself() {
        let dir = temp_dir("bundled");
        std::fs::create_dir_all(dir.join("ui-legacy")).unwrap();
        std::fs::write(dir.join("ui-legacy").join("index.html"), "").unwrap();
        assert!(!dir.join("vendor").exists());
        assert!(!dir.join("var").exists());
        assert_eq!(resolve_app_dir(&dir), dir);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn dev_target_dir_finds_repo_root_without_python_anchor() {
        let root = temp_dir("repo");
        std::fs::create_dir_all(root.join("rust").join("target").join("debug")).unwrap();
        std::fs::write(root.join("rust").join("Cargo.toml"), "").unwrap();
        std::fs::create_dir_all(root.join("ui-legacy")).unwrap();
        std::fs::write(root.join("ui-legacy").join("index.html"), "").unwrap();
        let exe_dir = root.join("rust").join("target").join("debug");
        assert_eq!(resolve_app_dir(&exe_dir), root);
        let _ = std::fs::remove_dir_all(&root);
    }
}
