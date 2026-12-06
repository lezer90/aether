//! Configuration for Aether.
//!
//! Reads `~/.config/aether/config.json` (or `$XDG_CONFIG_HOME/aether/config.json`),
//! merges it over sensible defaults, validates types and expands `~` / `$VARS` in
//! every path-like value. A missing file is created with the defaults on first run.
//! Invalid values never crash the app: they fall back to defaults and are reported
//! in `Config.warnings`.

use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};
use std::collections::BTreeMap;
use std::env;
use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::path::{Component, Path, PathBuf};

pub const THEME_PRESETS: &[&str] = &["sculk", "aether", "dark", "light"];
pub const VIEW_MODE_CHOICES: &[&str] = &["icons", "compact", "details"];
pub const PATH_KEYS: &[&str] = &["notes_dir", "chroma_path", "start_dir"];
pub const PATH_LIST_KEYS: &[&str] = &["watch_dirs", "bookmarks"];

fn home_dir() -> String {
    env::var("HOME")
        .ok()
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| "/".to_string())
}

fn expand_tilde(path: &str) -> String {
    let trimmed = path.trim();
    let home = home_dir();
    if trimmed == "~" {
        return home;
    }
    if let Some(rest) = trimmed.strip_prefix("~/") {
        return format!("{}/{}", home.trim_end_matches('/'), rest);
    }
    trimmed.to_string()
}

fn expand_vars(input: &str) -> String {
    let mut out = String::with_capacity(input.len());
    let chars: Vec<char> = input.chars().collect();
    let mut i = 0;
    while i < chars.len() {
        if chars[i] == '$' && i + 1 < chars.len() {
            if chars[i + 1] == '{' {
                if let Some(end_rel) = chars[i + 2..].iter().position(|&c| c == '}') {
                    let var_name: String = chars[i + 2..i + 2 + end_rel].iter().collect();
                    if let Ok(val) = env::var(&var_name) {
                        out.push_str(&val);
                    } else {
                        out.push_str("${");
                        out.push_str(&var_name);
                        out.push('}');
                    }
                    i += 3 + end_rel;
                    continue;
                }
            } else if chars[i + 1].is_ascii_alphanumeric() || chars[i + 1] == '_' {
                let mut end = i + 1;
                while end < chars.len() && (chars[end].is_ascii_alphanumeric() || chars[end] == '_') {
                    end += 1;
                }
                let var_name: String = chars[i + 1..end].iter().collect();
                if let Ok(val) = env::var(&var_name) {
                    out.push_str(&val);
                } else {
                    out.push('$');
                    out.push_str(&var_name);
                }
                i = end;
                continue;
            }
        }
        out.push(chars[i]);
        i += 1;
    }
    out
}

fn normpath(path: &str) -> String {
    if path.is_empty() {
        return ".".to_string();
    }
    let p = Path::new(path);
    let is_abs = p.is_absolute();
    let mut stack: Vec<String> = Vec::new();
    for comp in p.components() {
        match comp {
            Component::RootDir => {}
            Component::CurDir => {}
            Component::ParentDir => {
                if let Some(last) = stack.last() {
                    if last != ".." {
                        stack.pop();
                    } else if !is_abs {
                        stack.push("..".to_string());
                    }
                } else if !is_abs {
                    stack.push("..".to_string());
                }
            }
            Component::Normal(s) => {
                stack.push(s.to_string_lossy().into_owned());
            }
            Component::Prefix(pref) => {
                stack.push(pref.as_os_str().to_string_lossy().into_owned());
            }
        }
    }
    if is_abs {
        if stack.is_empty() {
            "/".to_string()
        } else {
            format!("/{}", stack.join("/"))
        }
    } else if stack.is_empty() {
        ".".to_string()
    } else {
        stack.join("/")
    }
}

/// Expand `~` and environment variables and normalise the path.
pub fn expand(path: &str) -> String {
    let tilde = expand_tilde(path);
    let enved = expand_vars(&tilde);
    normpath(&enved)
}

/// Contract a path under `$HOME` back to `~/...` for storage.
pub fn contract(path: &str) -> String {
    let home = home_dir();
    let home_trimmed = home.trim_end_matches('/');
    if path == home_trimmed {
        return "~".to_string();
    }
    let prefix = format!("{}/", home_trimmed);
    if let Some(rest) = path.strip_prefix(&prefix) {
        return format!("~/{}", rest);
    }
    path.to_string()
}

fn xdg(var: &str, fallback: &str) -> String {
    env::var(var)
        .ok()
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| expand_tilde(fallback))
}

pub fn config_dir() -> PathBuf {
    PathBuf::from(xdg("XDG_CONFIG_HOME", "~/.config")).join("aether")
}

pub fn data_dir() -> PathBuf {
    PathBuf::from(xdg("XDG_DATA_HOME", "~/.local/share")).join("aether")
}

pub fn config_file() -> PathBuf {
    config_dir().join("config.json")
}

pub fn state_dir() -> PathBuf {
    let d = PathBuf::from(xdg("XDG_STATE_HOME", "~/.local/state")).join("aether");
    let _ = fs::create_dir_all(&d);
    d
}

pub fn runtime_dir() -> PathBuf {
    let base = env::var("XDG_RUNTIME_DIR")
        .ok()
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| {
            let uid = unsafe { libc::geteuid() };
            format!("/tmp/aether-{}", uid)
        });
    let d = PathBuf::from(base).join("aether");
    if fs::create_dir_all(&d).is_ok() {
        let _ = fs::set_permissions(&d, fs::Permissions::from_mode(0o700));
    }
    d
}

/// All configuration values with 1:1 parity to Python `DEFAULTS`.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct ConfigValues {
    // ---- file manager
    pub start_dir: String,
    pub restore_session: bool,
    pub show_hidden: bool,
    pub view_mode: String,
    pub icon_size: i64,
    pub single_click: bool,
    pub confirm_trash: bool,
    pub confirm_delete: bool,
    pub show_thumbnails: bool,
    pub thumbnail_max_mb: f64,
    pub show_info_panel: bool,
    pub show_menubar: bool,
    /// `"sculk" | "aether" | "dark" | "light"` or a JSON object of token overrides.
    pub theme: Value,
    pub glass_opacity: f64,
    pub rice: Map<String, Value>,
    pub icon_theme: String,
    pub terminal: String,
    pub editor: String,
    pub editor_cmd: String,
    /// Dict or list of extension configs.
    pub extensions: Value,
    pub bookmarks: Vec<String>,
    pub keybindings: Map<String, Value>,

    // ---- time-travel / history / sandbox
    pub history_max_mb: i64,
    pub history_max_snapshots: i64,
    pub sandbox_network: bool,

    // ---- devices
    pub show_internal_partitions: bool,
    pub automount_removable: bool,
    pub open_on_automount: bool,

    // ---- updates
    pub check_updates: bool,

    // ---- content search / indexing
    pub content_search_enabled: bool,
    pub watch_dirs: Vec<String>,
    pub notes_dir: String,
    pub chroma_path: String,
    pub ollama_host: String,
    pub embed_model: String,
    pub chunk_size: i64,
    pub chunk_overlap: i64,
    pub enable_clipboard_watcher: bool,
    pub enable_file_watcher: bool,
    pub autostart_daemon: bool,
    pub ignore_dirs: Vec<String>,
    pub index_hidden_dirs: bool,
    pub max_file_size_mb: f64,
    pub max_pdf_size_mb: f64,
    pub clipboard_min_chars: i64,
    pub clipboard_max_chars: i64,
    pub clipboard_max_entries: i64,
    pub embed_batch_size: i64,
    pub search_debounce_ms: i64,
    pub search_limit: i64,
    pub shell_timeout_s: i64,
    pub request_timeout_s: f64,
}

impl Default for ConfigValues {
    fn default() -> Self {
        Self {
            start_dir: "~".to_string(),
            restore_session: true,
            show_hidden: false,
            view_mode: "icons".to_string(),
            icon_size: 64,
            single_click: false,
            confirm_trash: false,
            confirm_delete: true,
            show_thumbnails: true,
            thumbnail_max_mb: 30.0,
            show_info_panel: false,
            show_menubar: true,
            theme: Value::String("sculk".to_string()),
            glass_opacity: 0.82,
            rice: Map::new(),
            icon_theme: String::new(),
            terminal: String::new(),
            editor: String::new(),
            editor_cmd: String::new(),
            extensions: Value::Object(Map::new()),
            bookmarks: Vec::new(),
            keybindings: Map::new(),
            history_max_mb: 512,
            history_max_snapshots: 20,
            sandbox_network: false,
            show_internal_partitions: true,
            automount_removable: true,
            open_on_automount: false,
            check_updates: true,
            content_search_enabled: true,
            watch_dirs: vec!["~/projects".to_string(), "~/Documents".to_string()],
            notes_dir: "~/Notes".to_string(),
            chroma_path: "~/.local/share/aether/chroma".to_string(),
            ollama_host: "http://localhost:11434".to_string(),
            embed_model: "nomic-embed-text".to_string(),
            chunk_size: 800,
            chunk_overlap: 100,
            enable_clipboard_watcher: true,
            enable_file_watcher: true,
            autostart_daemon: true,
            ignore_dirs: vec![
                ".git",
                "node_modules",
                "__pycache__",
                "venv",
                ".venv",
                ".tox",
                ".mypy_cache",
                ".pytest_cache",
                ".cache",
                "dist",
                "build",
                "target",
                ".obsidian",
                ".trash",
                ".idea",
            ]
            .into_iter()
            .map(String::from)
            .collect(),
            index_hidden_dirs: false,
            max_file_size_mb: 2.0,
            max_pdf_size_mb: 50.0,
            clipboard_min_chars: 4,
            clipboard_max_chars: 20000,
            clipboard_max_entries: 5000,
            embed_batch_size: 32,
            search_debounce_ms: 250,
            search_limit: 25,
            shell_timeout_s: 60,
            request_timeout_s: 60.0,
        }
    }
}

fn defaults_map() -> Map<String, Value> {
    match serde_json::to_value(ConfigValues::default()) {
        Ok(Value::Object(m)) => m,
        _ => Map::new(),
    }
}

fn type_ok(default: &Value, value: &Value, key: &str) -> bool {
    if key == "theme" {
        return value.is_string() || value.is_object();
    }
    if key == "extensions" {
        return value.is_object() || value.is_array();
    }
    match default {
        Value::Bool(_) => value.is_boolean(),
        Value::Number(n) => {
            if n.is_f64() {
                value.is_number()
            } else {
                value.is_i64() || value.is_u64()
            }
        }
        Value::String(_) => value.is_string(),
        Value::Array(_) => value
            .as_array()
            .is_some_and(|arr| arr.iter().all(|v| v.is_string())),
        Value::Object(_) => value.is_object(),
        Value::Null => value.is_null(),
    }
}

/// Merge user JSON object over defaults, validating types, ranges, and expanding paths.
pub fn merge(user: &Map<String, Value>, warnings: &mut Vec<String>) -> ConfigValues {
    let defaults = defaults_map();
    let mut raw = defaults.clone();

    for (key, value) in user {
        let Some(def_val) = defaults.get(key) else {
            warnings.push(format!("unknown config key '{}' ignored", key));
            continue;
        };
        if !type_ok(def_val, value, key) {
            warnings.push(format!(
                "'{}' has the wrong type; using default {}",
                key, def_val
            ));
            continue;
        }
        if def_val.as_f64().is_some() && !def_val.is_i64() && !def_val.is_u64() {
            if let Some(f) = value.as_f64() {
                if let Some(num) = serde_json::Number::from_f64(f) {
                    raw.insert(key.clone(), Value::Number(num));
                }
            }
        } else {
            raw.insert(key.clone(), value.clone());
        }
    }

    let mut values: ConfigValues =
        serde_json::from_value(Value::Object(raw)).unwrap_or_default();

    // semantic validation
    if !VIEW_MODE_CHOICES.contains(&values.view_mode.as_str()) {
        warnings.push(format!(
            "'view_mode' must be one of {:?}; using \"icons\"",
            VIEW_MODE_CHOICES
        ));
        values.view_mode = "icons".to_string();
    }

    if let Value::String(ref s) = values.theme {
        let low = s.trim().to_lowercase();
        if !THEME_PRESETS.contains(&low.as_str()) {
            warnings.push(format!(
                "'theme' must be a dict or one of {:?}; using \"sculk\"",
                THEME_PRESETS
            ));
            values.theme = Value::String("sculk".to_string());
        } else {
            values.theme = Value::String(low);
        }
    }

    values.glass_opacity = values.glass_opacity.clamp(0.35, 1.0);
    values.history_max_mb = values.history_max_mb.max(32);
    values.history_max_snapshots = values.history_max_snapshots.clamp(1, 200);
    values.icon_size = values.icon_size.clamp(16, 256);
    values.embed_batch_size = values.embed_batch_size.clamp(1, 256);

    if values.chunk_size < 100 {
        warnings.push("chunk_size must be >= 100; using 800".to_string());
        values.chunk_size = 800;
    }
    if !(0 <= values.chunk_overlap && values.chunk_overlap < values.chunk_size / 2) {
        warnings.push("chunk_overlap must be >= 0 and < chunk_size/2; using 100".to_string());
        values.chunk_overlap = 100.min(values.chunk_size / 4);
    }

    values.ollama_host = values.ollama_host.trim_end_matches('/').to_string();
    if !values.ollama_host.starts_with("http://") && !values.ollama_host.starts_with("https://") {
        values.ollama_host = format!("http://{}", values.ollama_host);
    }

    values.start_dir = expand(&values.start_dir);
    values.notes_dir = expand(&values.notes_dir);
    values.chroma_path = expand(&values.chroma_path);

    values.watch_dirs = values
        .watch_dirs
        .into_iter()
        .filter(|p| !p.trim().is_empty())
        .map(|p| expand(&p))
        .collect();
    values.bookmarks = values
        .bookmarks
        .into_iter()
        .filter(|p| !p.trim().is_empty())
        .map(|p| expand(&p))
        .collect();

    values
}

#[derive(Debug, Clone)]
pub struct Config {
    pub values: ConfigValues,
    pub path: PathBuf,
    pub warnings: Vec<String>,
}

impl Config {
    /// `watch_dirs` plus `notes_dir`, de-duplicated, nested dirs removed.
    pub fn all_index_dirs(&self) -> Vec<String> {
        let mut dirs: Vec<String> = Vec::new();
        for d in self
            .values
            .watch_dirs
            .iter()
            .chain(std::iter::once(&self.values.notes_dir))
        {
            if !d.is_empty() && !dirs.contains(d) {
                dirs.push(d.clone());
            }
        }
        dirs.sort_by_key(|d| d.len());
        let mut out: Vec<String> = Vec::new();
        for d in dirs {
            let nested = out.iter().any(|o| {
                if d == *o {
                    return true;
                }
                let prefix = format!("{}/", o.trim_end_matches('/'));
                d.starts_with(&prefix)
            });
            if !nested {
                out.push(d);
            }
        }
        out
    }

    pub fn existing_index_dirs(&self) -> Vec<String> {
        self.all_index_dirs()
            .into_iter()
            .filter(|d| Path::new(d).is_dir())
            .collect()
    }

    pub fn get_value(&self, key: &str) -> Option<Value> {
        serde_json::to_value(&self.values)
            .ok()
            .and_then(|v| v.as_object().and_then(|m| m.get(key).cloned()))
    }

    /// Persist the current values atomically (home paths are written back as `~/...`).
    pub fn save(&self) -> std::io::Result<()> {
        if let Some(parent) = self.path.parent() {
            fs::create_dir_all(parent)?;
        }
        let mut out = self.values.clone();
        out.start_dir = contract(&out.start_dir);
        out.notes_dir = contract(&out.notes_dir);
        out.chroma_path = contract(&out.chroma_path);
        out.watch_dirs = out.watch_dirs.iter().map(|p| contract(p)).collect();
        out.bookmarks = out.bookmarks.iter().map(|p| contract(p)).collect();

        // Serialize to a BTreeMap so keys stay deterministic, matching Python's json.dump
        let val = serde_json::to_value(&out).map_err(std::io::Error::other)?;
        let ordered: BTreeMap<String, Value> =
            serde_json::from_value(val).map_err(std::io::Error::other)?;
        let mut json_str =
            serde_json::to_string_pretty(&ordered).map_err(std::io::Error::other)?;
        json_str.push('\n');

        let tmp = PathBuf::from(format!("{}.tmp", self.path.display()));
        fs::write(&tmp, json_str)?;
        fs::rename(&tmp, &self.path)?;
        Ok(())
    }
}

pub fn load(path: Option<&Path>, create: bool) -> Config {
    let resolved_path = match path {
        Some(p) => p.to_path_buf(),
        None => env::var("AETHER_CONFIG")
            .ok()
            .filter(|s| !s.is_empty())
            .map(PathBuf::from)
            .unwrap_or_else(config_file),
    };

    let mut warnings: Vec<String> = Vec::new();
    let mut user = Map::new();

    if resolved_path.exists() {
        match fs::read_to_string(&resolved_path) {
            Ok(contents) => match serde_json::from_str::<Value>(&contents) {
                Ok(Value::Object(map)) => user = map,
                Ok(_) => warnings.push(format!(
                    "{}: top level must be a JSON object; using defaults",
                    resolved_path.display()
                )),
                Err(exc) => warnings.push(format!("{}: {}; using defaults", resolved_path.display(), exc)),
            },
            Err(exc) => warnings.push(format!("{}: {}; using defaults", resolved_path.display(), exc)),
        }
    } else if create {
        let write_res = (|| -> std::io::Result<()> {
            if let Some(parent) = resolved_path.parent() {
                fs::create_dir_all(parent)?;
            }
            let mut json_str = serde_json::to_string_pretty(&ConfigValues::default())
                .map_err(std::io::Error::other)?;
            json_str.push('\n');
            fs::write(&resolved_path, json_str)
        })();
        if let Err(exc) = write_res {
            warnings.push(format!("could not create {}: {}", resolved_path.display(), exc));
        }
    }

    let values = merge(&user, &mut warnings);
    Config {
        values,
        path: resolved_path,
        warnings,
    }
}

pub fn load_ui_config(path: Option<&Path>, create: bool) -> (Config, Vec<String>) {
    let cfg = load(path, create);
    let warnings = cfg.warnings.clone();
    (cfg, warnings)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_expand_and_contract() {
        let home = home_dir();
        assert_eq!(expand("~"), normpath(&home));
        assert_eq!(expand("~/projects/../Notes"), format!("{}/Notes", home.trim_end_matches('/')));
        assert_eq!(contract(&home), "~");
        assert_eq!(contract(&format!("{}/Notes", home.trim_end_matches('/'))), "~/Notes");
    }

    #[test]
    fn test_merge_validation() {
        let mut user = Map::new();
        user.insert("unknown_key".into(), Value::Bool(true));
        user.insert("icon_size".into(), Value::Number(999.into()));
        user.insert("view_mode".into(), Value::String("invalid".into()));
        user.insert("chunk_size".into(), Value::Number(50.into()));
        user.insert("ollama_host".into(), Value::String("localhost:11434/".into()));

        let mut warnings = Vec::new();
        let cfg = merge(&user, &mut warnings);
        assert_eq!(cfg.icon_size, 256);
        assert_eq!(cfg.view_mode, "icons");
        assert_eq!(cfg.chunk_size, 800);
        assert_eq!(cfg.ollama_host, "http://localhost:11434");
        assert!(warnings.len() >= 3);
    }
}
