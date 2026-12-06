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

### `src/trash.rs` (from `aether/trash.py`)
- `TrashError(String)`, `TrashRecord { original, trashed, info }`, `TrashItem { name, trashed, info, original, deleted, trash_dir }`.
- Functions: `home_trash()`, `trash_dirs()`, `put(&Path)`, `restore(&TrashRecord)`, `read_info(&Path)`, `list_items()`, `count()`, `restore_item(&TrashItem, Option<&str>)`, `delete_item(&TrashItem)`, `empty(Option<&AtomicBool>)`.

### `src/fileops.rs` (from `aether/fileops.py`)
- `Cancelled`, `CHUNK = 1 << 20`, `unique_name(&Path, &str)`, `is_within(&Path, &Path)`, `remove_any(&Path)`, `tree_stats(&Path, Option<&AtomicBool>)`.
- `ConflictRequest` (Condvar-backed), `ConflictResponse`, `UndoRecord`, `undo(&UndoRecord) -> Vec<String>`.
- `JobContext` (Arc-shared atomic progress, errors, cancel, conflict handler) + `Job` trait + `start_job`.
- `TransferJob`, `TrashJob`, `DeleteJob`, `CallableJob`.
- Quick ops: `rename`, `make_dir`, `make_file`, `make_links`, `plan_batch_rename`, `apply_batch_rename`, `chmod_tree`.

### `src/archives.rs` (from `aether/archives.py`)
- `EXTRACTABLE`, `FORMATS`, `BROWSABLE_ARCHIVES`, `ARCHIVE_URI_PREFIX = "archive://"`.
- `ArchiveError::{Cancelled, Message(String)}`, `ArchiveEntry { name, inner_path, is_dir, size, mtime }`.
- Functions: `is_archive`, `archive_stem`, `available_formats`, `extract`, `compress`, `is_browsable_archive`, `make_archive_uri`, `parse_archive_uri`, `list_archive`, `list_archive_dir`, `read_archive_member`, `extract_member`, `extract_member_temp`.
- Note: `flate2` uses `default-features = false, features = ["rust_backend"]` in `Cargo.toml` so offline builds work with `miniz_oxide`.

### `src/apps.rs` (from `aether/apps.py`)
- `DesktopApp { id, name, exec, icon, terminal, mime_types, no_display, path, generic_name }` with `argv(&[String])` and `accepts_multiple()`.
- `parse_desktop_file(&Path, &str) -> Option<DesktopApp>`.
- `AppRegistry { pub apps: HashMap<String, DesktopApp> }` with `new`, `reload`, `for_mime`, `default_for`, `visible`, `set_default`.
- `launch(&DesktopApp, &[String], Option<&[String]>, Option<&Path>)`, `launch_command(&str, &[String], Option<&Path>)`.

### `src/sandbox.rs` (from `aether/sandbox.py`)
- `SCRIPT_EXTS`, `APPIMAGE_EXTS`, `SandboxError(String)`, `SandboxRun { argv, workdir, cleanup() }`.
- `bwrap_available()`, `is_detonatable(&Path)`, `build_bwrap_command(&Path, bool, bool, Option<bool>)`, `spawn_detonate(&Path, bool, bool)`.

### `src/git_radar.rs` (from `aether/git_radar.py`)
- `CODE_EXTS`, `SKIP_DIRS`, `GitStatusInfo { root, branch, dirty_count, file_badges, dir_badges, fetched_at }`, `ImportHit { importer, line, statement, target }`.
- `find_repo_root(&Path)`, `inspect_git(&Path, bool)`, `invalidate_git(&Path)`, `find_importers(&[PathBuf], usize, usize)`.

### `src/devices.rs` (from `aether/devices.py`)
- `DeviceError { message, can_retry_readonly }`, `Device { path, name, label, fstype, size, mountpoints, removable, transport, model, uuid, disk, kind, read_only, encrypted, locked, container, children }`.
- `human_size(u64)`, `parse_lsblk(&Value, bool)`, `network_mounts(Option<&Path>)`, `list_devices(bool)`.
- UDisks2 actions: `mount`, `unmount`, `unlock`, `lock`, `eject`, `mount_by_path`.
- `DeviceMonitor` (background polling thread with `start`, `stop`, `refresh`, `devices`, `error`).

### `src/rice.rs` (from `aether/rice.py`)
- `PALETTES`, `MOTION_LEVELS`, `BACKGROUNDS`, `DENSITIES`, `PRESETS`, `default_rice()`.
- `mix`, `rgba`, `normalize`, `apply_preset`, `theme_dict`, `is_dark`, `extra_qss`, `export_json`, `import_json`.

### `src/history.rs` (from `aether/history.py`)
- `SKIP_SNAPSHOT_DIRS`, `history_root()`, `undo_db_path()`, `detect_filesystem(&Path)`.
- `Snapshot`, `SnapshotDiff`, `TimeTravelStore` (`new`, `with_root`, `create_snapshot`, `list_snapshots`, `diff_snapshot`, `restore_snapshot`).
- `UndoEntry`, `PersistentUndoDB` (SQLite via `rusqlite`: `new`, `push`, `peek_latest`, `list_pending`, `mark_undone`).

### `src/updater.rs` (from `aether/updater.py`)
- `UpdateError(String)`, `Release { version, tag, name, notes, url, tarball_url, checksums_url, published }`.
- `parse_version`, `is_newer`, `repo_configured`, `check_latest`, `install_type`, `describe_install`, `apply_managed`, `rollback`, `apply_git`, `apply`.

### `src/parser.rs` (from `aether/parser.py`)
- `Chunk { text, line, source_type }`, `ParseError(String)`.
- `source_type`, `classify`, `is_ignored_path`, `iter_files`, `looks_binary`, `read_text`, `chunk_lines`, `chunk_markdown`, `parse_pdf` (via `pdftotext`), `parse_file`, `chunk_plain_text`, `looks_like_code`.

### `src/actions.rs` (from `aether/actions.py`)
- `LaunchError(String)`, `spawn_detached`, `find_terminal`, `editor_argv`, `open_file`, `open_in_codium`.
- `DaemonControl` trait (implemented later by `AetherDaemon` in `src/daemon.rs`).
- `ActionResult`, `Action`, `ActionRouter` (`is_command`, `projects`, `suggest`, `resolve`, `run_shell_cmd`).
