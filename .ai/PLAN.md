# Aether Python -> Rust 1:1 Port Plan

## Tech Stack (Locked)
- GUI: `gtk4` (0.11) + `libadwaita` (0.9)
- Async: `tokio`
- HTTP / JSON: `reqwest` + `serde` / `serde_json`
- File Watcher / Archives: `notify`, `zip`, `tar`
- Local Storage: `rusqlite`

## Module Mapping
### Core
- `aether/__init__.py` -> `src/lib.rs`
- `aether/config.py` -> `src/config.rs`
- `aether/keybindings.py` -> `src/keybindings.rs`
- `aether/trash.py` -> `src/trash.rs`
- `aether/fileops.py` -> `src/fileops.rs`
- `aether/archives.py` -> `src/archives.rs`
- `aether/apps.py` -> `src/apps.rs`
- `aether/devices.py` -> `src/devices.rs`
- `aether/git_radar.py` -> `src/git_radar.rs`
- `aether/history.py` -> `src/history.rs`
- `aether/sandbox.py` -> `src/sandbox.rs`
- `aether/rice.py` -> `src/rice.rs`
- `aether/updater.py` -> `src/updater.rs`
- `aether/actions.py` -> `src/actions.rs`
- `aether/parser.py` -> `src/parser.rs`
- `aether/embedder.py` -> `src/embedder.rs`
- `aether/database.py` -> `src/database.rs`
- `aether/backend.py` -> `src/backend.rs`
- `aether/service.py` -> `src/service.rs`
- `aether/daemon.py` -> `src/daemon.rs`
- `aether/app.py` / `aether/__main__.py` -> `src/main.rs`

### UI (`src/ui/`)
- `aether/ui/__init__.py` -> `src/ui/mod.rs`
- `aether/ui/palette.py`, `theme.py`, `icons.py`, `motion.py`
- `aether/ui/async_model.py`, `jobs.py`, `views.py`, `pane.py`
- `aether/ui/sidebar.py`, `infopanel.py`, `terminal.py`, `search.py`
- `aether/ui/dialogs.py`, `settings.py`, `launcher.py`, `canvas.py`
- `aether/ui/timeline.py`, `ricing.py`, `mainwindow.py`
