# Shared Technical Notes & Types

## Crate & Build Setup
- `Cargo.toml` uses the locked stack: `gtk4 = "0.11"`, `libadwaita = "0.9"`, `tokio = "1"`, `reqwest = "0.12"`, `serde` / `serde_json`, `notify = "8"`, `zip = "2"`, `tar = "0.4"`, `rusqlite = "0.32"`.
- Dependencies are fetched; `cargo check --offline` and `cargo test --offline` work cleanly in the sandbox.

## Module Notes

### `src/lib.rs` (from `aether/__init__.py`)
- Constants: `VERSION`, `APP_NAME`, `APP_ID`, `GITHUB_REPO`, `HOMEPAGE`.

### `src/config.rs` (from `aether/config.py`)
- `ConfigValues`: strongly-typed struct holding all 52 config keys with `Default` matching Python `DEFAULTS`.
  - `theme: serde_json::Value` (`"sculk" | "aether" | "dark" | "light"` or JSON object of token overrides).
  - `extensions: serde_json::Value` (JSON object or array).
  - `rice: serde_json::Map<String, Value>`, `keybindings: serde_json::Map<String, Value>`.
- `Config { pub values: ConfigValues, pub path: PathBuf, pub warnings: Vec<String> }`:
  - `all_index_dirs(&self) -> Vec<String>`, `existing_index_dirs(&self) -> Vec<String>`, `get_value(&self, key: &str) -> Option<Value>`, `save(&self) -> std::io::Result<()>`.
- Functions: `load(path: Option<&Path>, create: bool) -> Config`, `load_ui_config(...) -> (Config, Vec<String>)`, `merge(...)`, `expand(&str) -> String`, `contract(&str) -> String`, `config_dir()`, `data_dir()`, `config_file()`, `state_dir()`, `runtime_dir()`.

### `src/keybindings.rs` (from `aether/keybindings.py`)
- `ActionDef { id, label, category, defaults, icon }` and `ACTIONS: &[ActionDef]`.
- `VIEW_SCOPED: &[&str]`, `by_id(&str) -> Option<&'static ActionDef>`, `normalize(&str) -> String`.
- `Keymap { pub warnings: Vec<String>, pub bindings: HashMap<String, Vec<String>> }`:
  - `Keymap::new(overrides: Option<&Map<String, Value>>)`, `get`, `set`, `conflicts`, `who_uses`, `overrides`.
