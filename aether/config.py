"""Configuration for Aether.

Reads ``~/.config/aether/config.json`` (or ``$XDG_CONFIG_HOME/aether/config.json``),
merges it over sensible defaults, validates types and expands ``~`` / ``$VARS`` in
every path-like value. A missing file is created with the defaults on first run.
Invalid values never crash the app: they fall back to defaults and are reported
in ``Config.warnings``.
"""

from __future__ import annotations

import copy
import json
import logging
import os
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger(__name__)


def _xdg(var: str, fallback: str) -> str:
    return os.environ.get(var) or os.path.expanduser(fallback)


CONFIG_DIR = os.path.join(_xdg("XDG_CONFIG_HOME", "~/.config"), "aether")
DATA_DIR = os.path.join(_xdg("XDG_DATA_HOME", "~/.local/share"), "aether")
CONFIG_FILE = os.path.join(CONFIG_DIR, "config.json")

DEFAULTS: dict[str, Any] = {
    # ---- file manager
    "start_dir": "~",
    "restore_session": True,
    "show_hidden": False,
    "view_mode": "icons",            # icons | compact | details
    "icon_size": 64,
    "single_click": False,
    "confirm_trash": False,
    "confirm_delete": True,
    "show_thumbnails": True,
    "thumbnail_max_mb": 30.0,
    "show_info_panel": False,
    "show_menubar": True,
    "theme": "sculk",                # sculk | aether | dark | light | {token overrides}
    "glass_opacity": 0.82,
    "rice": {},
    "icon_theme": "",                # empty: auto-detect (Papirus, Breeze, Adwaita, ...)
    "terminal": "",
    "editor": "",
    "editor_cmd": "",
    "extensions": {},                # dict or list of extension configs
    "bookmarks": [],
    "keybindings": {},
    # ---- time-travel / history / sandbox
    "history_max_mb": 512,
    "history_max_snapshots": 20,
    "sandbox_network": False,
    # ---- devices
    "show_internal_partitions": True,
    "automount_removable": True,
    "open_on_automount": False,
    # ---- updates
    "check_updates": True,
    # ---- content search / indexing
    "content_search_enabled": True,
    "watch_dirs": ["~/projects", "~/Documents"],
    "notes_dir": "~/Notes",
    "chroma_path": "~/.local/share/aether/chroma",
    "ollama_host": "http://localhost:11434",
    "embed_model": "nomic-embed-text",
    "chunk_size": 800,
    "chunk_overlap": 100,
    "enable_clipboard_watcher": True,
    "enable_file_watcher": True,
    "autostart_daemon": True,
    "ignore_dirs": [
        ".git", "node_modules", "__pycache__", "venv", ".venv", ".tox", ".mypy_cache",
        ".pytest_cache", ".cache", "dist", "build", "target", ".obsidian", ".trash", ".idea",
    ],
    "index_hidden_dirs": False,
    "max_file_size_mb": 2.0,
    "max_pdf_size_mb": 50.0,
    "clipboard_min_chars": 4,
    "clipboard_max_chars": 20000,
    "clipboard_max_entries": 5000,
    "embed_batch_size": 32,
    "search_debounce_ms": 250,
    "search_limit": 25,
    "shell_timeout_s": 60,
    "request_timeout_s": 60.0,
}

THEME_PRESETS = {"sculk", "aether", "dark", "light"}

CHOICES = {
    "view_mode": {"icons", "compact", "details"},
}

PATH_KEYS = {"notes_dir", "chroma_path", "start_dir"}
PATH_LIST_KEYS = {"watch_dirs", "bookmarks"}


def expand(path: str) -> str:
    """Expand ``~`` and environment variables and normalise the path."""
    return os.path.normpath(os.path.expandvars(os.path.expanduser(path.strip())))


def contract(path: str) -> str:
    home = os.path.expanduser("~")
    if path == home:
        return "~"
    if path.startswith(home + os.sep):
        return "~" + path[len(home):]
    return path


def state_dir() -> str:
    d = os.path.join(_xdg("XDG_STATE_HOME", "~/.local/state"), "aether")
    os.makedirs(d, exist_ok=True)
    return d


def runtime_dir() -> str:
    base = os.environ.get("XDG_RUNTIME_DIR") or os.path.join("/tmp", f"aether-{os.getuid()}")
    d = os.path.join(base, "aether")
    os.makedirs(d, mode=0o700, exist_ok=True)
    return d


def _type_ok(default: Any, value: Any, key: str = "") -> bool:
    if key == "theme":
        return isinstance(value, (str, dict))
    if key == "extensions":
        return isinstance(value, (dict, list))
    if isinstance(default, bool):
        return isinstance(value, bool)
    if isinstance(default, float):
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if isinstance(default, int):
        return isinstance(value, int) and not isinstance(value, bool)
    if isinstance(default, list):
        return isinstance(value, list) and all(isinstance(v, str) for v in value)
    if isinstance(default, dict):
        return isinstance(value, dict)
    return isinstance(value, type(default))


@dataclass
class Config:
    values: dict[str, Any]
    path: str = CONFIG_FILE
    warnings: list[str] = field(default_factory=list)

    def __getattr__(self, name: str) -> Any:
        # Only called when normal attribute lookup fails -> expose config keys as attributes.
        values = self.__dict__.get("values")
        if values is not None and name in values:
            return values[name]
        raise AttributeError(name)

    def __getitem__(self, key: str) -> Any:
        return self.values[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self.values.get(key, default)

    @property
    def all_index_dirs(self) -> list[str]:
        """watch_dirs plus notes_dir, de-duplicated, nested dirs removed."""
        dirs = []
        for d in [*self.values["watch_dirs"], self.values["notes_dir"]]:
            if d and d not in dirs:
                dirs.append(d)
        dirs.sort(key=len)
        out: list[str] = []
        for d in dirs:
            if not any(d == o or d.startswith(o.rstrip(os.sep) + os.sep) for o in out):
                out.append(d)
        return out

    def existing_index_dirs(self) -> list[str]:
        return [d for d in self.all_index_dirs if os.path.isdir(d)]

    def save(self) -> None:
        """Persist the current values atomically (home paths are written back as ~/...)."""
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        out = dict(self.values)
        for key in PATH_KEYS:
            out[key] = contract(out[key])
        for key in PATH_LIST_KEYS:
            out[key] = [contract(p) for p in out[key]]
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(out, fh, indent=2)
            fh.write("\n")
        os.replace(tmp, self.path)


def merge(user: dict[str, Any], warnings: list[str]) -> dict[str, Any]:
    values = copy.deepcopy(DEFAULTS)
    for key, value in user.items():
        if key not in DEFAULTS:
            warnings.append(f"unknown config key '{key}' ignored")
            continue
        if not _type_ok(DEFAULTS[key], value, key):
            warnings.append(f"'{key}' has the wrong type; using default {DEFAULTS[key]!r}")
            continue
        values[key] = float(value) if isinstance(DEFAULTS[key], float) else value

    # semantic validation
    for key, allowed in CHOICES.items():
        if values[key] not in allowed:
            warnings.append(f"'{key}' must be one of {sorted(allowed)}; using {DEFAULTS[key]!r}")
            values[key] = DEFAULTS[key]
    if isinstance(values["theme"], str):
        low = values["theme"].strip().lower()
        if low not in THEME_PRESETS:
            warnings.append(f"'theme' must be a dict or one of {sorted(THEME_PRESETS)}; using {DEFAULTS['theme']!r}")
            values["theme"] = DEFAULTS["theme"]
        else:
            values["theme"] = low
    values["glass_opacity"] = max(0.35, min(1.0, float(values["glass_opacity"])))
    values["history_max_mb"] = max(32, int(values["history_max_mb"]))
    values["history_max_snapshots"] = max(1, min(200, int(values["history_max_snapshots"])))
    values["icon_size"] = max(16, min(256, values["icon_size"]))
    values["embed_batch_size"] = max(1, min(256, values["embed_batch_size"]))
    if values["chunk_size"] < 100:
        warnings.append("chunk_size must be >= 100; using 800")
        values["chunk_size"] = 800
    if not 0 <= values["chunk_overlap"] < values["chunk_size"] // 2:
        warnings.append("chunk_overlap must be >= 0 and < chunk_size/2; using 100")
        values["chunk_overlap"] = min(100, values["chunk_size"] // 4)
    values["ollama_host"] = values["ollama_host"].rstrip("/")
    if not values["ollama_host"].startswith(("http://", "https://")):
        values["ollama_host"] = "http://" + values["ollama_host"]

    for key in PATH_KEYS:
        values[key] = expand(values[key])
    for key in PATH_LIST_KEYS:
        values[key] = [expand(p) for p in values[key] if p.strip()]
    return values


def load_ui_config(path: str | None = None, create: bool = False) -> tuple[Config, list[str]]:
    """Convenience loader returning ``(Config, warnings)``."""
    cfg = load(path, create=create)
    return cfg, cfg.warnings


def load(path: str | None = None, create: bool = True) -> Config:
    path = path or os.environ.get("AETHER_CONFIG") or CONFIG_FILE
    warnings: list[str] = []
    user: dict[str, Any] = {}
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                user = loaded
            else:
                warnings.append(f"{path}: top level must be a JSON object; using defaults")
        except (OSError, json.JSONDecodeError) as exc:
            warnings.append(f"{path}: {exc}; using defaults")
    elif create:
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(DEFAULTS, fh, indent=2)
                fh.write("\n")
            log.info("wrote default config to %s", path)
        except OSError as exc:
            warnings.append(f"could not create {path}: {exc}")
    cfg = Config(merge(user, warnings), path, warnings)
    for w in warnings:
        log.warning("config: %s", w)
    return cfg
