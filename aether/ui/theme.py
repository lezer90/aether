"""Glassmorphic Aether / Sculk theme engine, QSS generator, and live watchdog hot-reload."""

from __future__ import annotations

import logging
import os
import threading
from typing import Any

from PyQt6.QtCore import QEasingCurve, QObject, QPropertyAnimation, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QPalette
from PyQt6.QtWidgets import QGraphicsOpacityEffect, QWidget

log = logging.getLogger(__name__)

SCULK = {
    "window": "#0a0e14",
    "window_rgba": "rgba(10, 14, 20, 0.82)",
    "base": "#0d1219",
    "base_rgba": "rgba(10, 14, 20, 0.72)",
    "alt": "#111720",
    "surface": "#121820",
    "surface_rgba": "rgba(18, 24, 32, 0.86)",
    "sidebar": "#0a0e14",
    "sidebar_rgba": "rgba(10, 14, 20, 0.78)",
    "border": "#1b3844",
    "border_rgba": "rgba(0, 188, 212, 0.18)",
    "border_strong": "rgba(0, 188, 212, 0.42)",
    "text": "#e6edf3",
    "muted": "#8fa3b8",
    "faint": "#5c6f84",
    "accent": "#00bcd4",
    "glow": "#80d8ff",
    "accent_soft": "#10323c",
    "accent_soft_rgba": "rgba(0, 188, 212, 0.16)",
    "highlight": "#14414f",
    "highlight_rgba": "rgba(0, 188, 212, 0.24)",
    "gold": "#ffca28",
    "ok": "#4cc38a",
    "warn": "#ffca28",
    "error": "#ef6b73",
    "button": "#151d27",
    "button_rgba": "rgba(21, 29, 39, 0.85)",
    "tooltip": "#121820",
    "radius": "10px",
    "radius_sm": "8px",
    "radius_lg": "12px",
}

DARK = dict(SCULK)
AETHER = dict(SCULK)

LIGHT = {
    "window": "#f3f5f8",
    "window_rgba": "rgba(243, 245, 248, 0.92)",
    "base": "#ffffff",
    "base_rgba": "rgba(255, 255, 255, 0.92)",
    "alt": "#f7f9fc",
    "surface": "#ffffff",
    "surface_rgba": "rgba(255, 255, 255, 0.95)",
    "sidebar": "#eaedf2",
    "sidebar_rgba": "rgba(234, 237, 242, 0.90)",
    "border": "#cfd8e3",
    "border_rgba": "rgba(14, 142, 163, 0.22)",
    "border_strong": "rgba(14, 142, 163, 0.48)",
    "text": "#1a222b",
    "muted": "#55616e",
    "faint": "#87929d",
    "accent": "#0097a7",
    "glow": "#00bcd4",
    "accent_soft": "#d4eff3",
    "accent_soft_rgba": "rgba(0, 151, 167, 0.14)",
    "highlight": "#bce7ee",
    "highlight_rgba": "rgba(0, 151, 167, 0.22)",
    "gold": "#c68a00",
    "ok": "#1f8f5b",
    "warn": "#b27300",
    "error": "#c8303b",
    "button": "#ffffff",
    "button_rgba": "rgba(255, 255, 255, 0.92)",
    "tooltip": "#ffffff",
    "radius": "10px",
    "radius_sm": "8px",
    "radius_lg": "12px",
}

THEMES = {"sculk": SCULK, "aether": AETHER, "dark": DARK, "light": LIGHT}


def _config_dir() -> str:
    xdg = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(xdg, "aether")


def theme_qss_path() -> str:
    return os.path.join(_config_dir(), "theme.qss")


def is_dark(theme: str | dict[str, Any]) -> bool:
    if isinstance(theme, dict):
        preset = str(theme.get("preset", theme.get("mode", "sculk"))).lower()
        return preset != "light"
    return str(theme).lower() != "light"


def colors(theme: str | dict[str, Any] = "sculk", glass_opacity: float | None = None) -> dict[str, str]:
    """Resolve color tokens from a preset string or a custom token dictionary."""
    if isinstance(theme, dict):
        preset = str(theme.get("preset", theme.get("mode", "sculk"))).lower()
        base = dict(THEMES.get(preset, SCULK))
        for k, v in theme.items():
            if k in base and isinstance(v, str) and v.strip():
                base[k] = v.strip()
        # Allow shorthand overrides in theme dict (e.g. {"bg": "#0a0e14", "accent": "#00bcd4"})
        if "bg" in theme and isinstance(theme["bg"], str):
            base["window"] = theme["bg"]
            base["base"] = theme["bg"]
        if "card" in theme and isinstance(theme["card"], str):
            base["surface"] = theme["card"]
    else:
        base = dict(THEMES.get(str(theme).lower(), SCULK))
    if glass_opacity is not None and is_dark(theme):
        op = max(0.35, min(1.0, float(glass_opacity)))
        w = QColor(base["window"])
        s = QColor(base["surface"])
        if w.isValid():
            base["window_rgba"] = f"rgba({w.red()}, {w.green()}, {w.blue()}, {op:.2f})"
            base["sidebar_rgba"] = f"rgba({w.red()}, {w.green()}, {w.blue()}, {max(0.30, op - 0.04):.2f})"
            base["base_rgba"] = f"rgba({w.red()}, {w.green()}, {w.blue()}, {max(0.25, op - 0.10):.2f})"
        if s.isValid():
            base["surface_rgba"] = f"rgba({s.red()}, {s.green()}, {s.blue()}, {min(0.96, op + 0.06):.2f})"
    return base


def _solid(value: str, fallback: str) -> QColor:
    c = QColor(value)
    return c if c.isValid() else QColor(fallback)


def palette(theme: str | dict[str, Any] = "sculk") -> QPalette:
    c = colors(theme)
    pal = QPalette()
    R = QPalette.ColorRole
    pairs = {
        R.Window: c["window"], R.WindowText: c["text"], R.Base: c["base"], R.AlternateBase: c["alt"],
        R.Text: c["text"], R.Button: c["button"], R.ButtonText: c["text"], R.BrightText: c["gold"],
        R.Highlight: c["highlight"], R.HighlightedText: c["text"], R.ToolTipBase: c["tooltip"],
        R.ToolTipText: c["text"], R.PlaceholderText: c["faint"], R.Link: c["glow"], R.LinkVisited: c["accent"],
        R.Light: c["surface"], R.Midlight: c["border"], R.Mid: c["border"], R.Dark: c["sidebar"],
        R.Shadow: "#000000",
    }
    for role, value in pairs.items():
        pal.setColor(role, _solid(value, "#0a0e14"))
    for role in (R.Text, R.WindowText, R.ButtonText):
        pal.setColor(QPalette.ColorGroup.Disabled, role, _solid(c["faint"], "#5c6f84"))
    pal.setColor(QPalette.ColorGroup.Inactive, R.Highlight, _solid(c["accent_soft"], "#10323c"))
    return pal


def stylesheet(theme: str | dict[str, Any] = "sculk", glass_opacity: float | None = None) -> str:
    c = colors(theme, glass_opacity=glass_opacity)
    qss = f"""/* Aether Glassmorphic Sculk Theme — auto-generated from config.json, live hot-reloaded */
#AetherRoot {{
    background: {c['window_rgba']};
}}
QMainWindow {{
    background: {c['window_rgba']};
    color: {c['text']};
}}
QDialog, QMessageBox {{
    background: {c['surface']};
    color: {c['text']};
}}
QMainWindow::separator {{
    width: 1px;
    height: 1px;
    background: {c['border_rgba']};
}}
QMenuBar {{
    background: {c['window_rgba']};
    color: {c['text']};
    border-bottom: 1px solid {c['border_rgba']};
    padding: 2px 6px;
}}
QMenuBar::item {{
    padding: 4px 10px;
    border-radius: 6px;
}}
QMenuBar::item:selected {{
    background: {c['accent_soft_rgba']};
    color: {c['glow']};
}}
QToolBar {{
    border: none;
    border-bottom: 1px solid {c['border_rgba']};
    padding: 5px 8px;
    spacing: 4px;
    background: {c['window_rgba']};
}}
QToolBar QToolButton {{
    border: 1px solid transparent;
    border-radius: {c['radius_sm']};
    padding: 5px 7px;
    color: {c['text']};
    background: transparent;
}}
QToolBar QToolButton:hover {{
    background: {c['accent_soft_rgba']};
    border-color: {c['border_rgba']};
    color: {c['glow']};
}}
QToolBar QToolButton:checked {{
    background: {c['highlight_rgba']};
    border-color: {c['accent']};
    color: {c['glow']};
}}
QToolBar QToolButton:disabled {{
    color: {c['faint']};
}}
#SidebarContainer {{
    background: {c['sidebar_rgba']};
    border-right: 1px solid {c['border_rgba']};
}}
#SidebarTabs {{
    background: {c['surface_rgba']};
    border: 1px solid {c['border_rgba']};
    border-radius: {c['radius']};
    padding: 3px;
}}
#SidebarTabBtn {{
    border: 1px solid transparent;
    border-radius: 7px;
    padding: 4px 8px;
    color: {c['muted']};
    background: transparent;
    font-size: 11px;
    font-weight: 600;
}}
#SidebarTabBtn:hover {{
    color: {c['text']};
    background: {c['accent_soft_rgba']};
}}
#SidebarTabBtn:checked {{
    color: {c['glow']};
    background: {c['highlight_rgba']};
    border-color: {c['border_strong']};
}}
#Sidebar {{
    background: transparent;
    border: none;
    padding: 2px 4px;
}}
#Sidebar::item {{
    padding: 4px 6px;
    border-radius: {c['radius_sm']};
}}
#Sidebar::item:selected {{
    background: {c['highlight_rgba']};
    color: {c['glow']};
}}
#Sidebar::item:hover:!selected {{
    background: {c['accent_soft_rgba']};
}}
QListView, QTreeView, QTreeWidget, QListWidget {{
    background: {c['base_rgba']};
    alternate-background-color: {c['surface_rgba']};
    border: none;
    color: {c['text']};
    selection-background-color: {c['highlight_rgba']};
    selection-color: {c['text']};
    outline: none;
}}
QListView::item, QTreeView::item {{
    border-radius: {c['radius_sm']};
    padding: 2px 4px;
}}
QListView::item:hover:!selected, QTreeView::item:hover:!selected {{
    background: {c['accent_soft_rgba']};
}}
#Breadcrumb {{
    background: {c['surface_rgba']};
    border: 1px solid {c['border_rgba']};
    border-radius: {c['radius']};
}}
#Breadcrumb[active="true"] {{
    border-color: {c['accent']};
}}
#Crumb {{
    border: none;
    border-radius: 6px;
    padding: 3px 8px;
    color: {c['muted']};
    background: transparent;
}}
#Crumb:hover {{
    background: {c['accent_soft_rgba']};
    color: {c['glow']};
}}
#Crumb[current="true"] {{
    color: {c['text']};
    font-weight: 600;
}}
#CrumbSep {{
    color: {c['faint']};
    padding: 0 2px;
}}
#PaneStatus {{
    color: {c['muted']};
    padding: 4px 10px;
    border-top: 1px solid {c['border_rgba']};
    background: {c['window_rgba']};
}}
#FilterBar {{
    border-top: 1px solid {c['border_rgba']};
    background: {c['surface_rgba']};
}}
#Banner {{
    background: {c['accent_soft_rgba']};
    border-bottom: 1px solid {c['accent']};
    padding: 6px 10px;
}}
#Placeholder {{
    color: {c['faint']};
    font-size: 14px;
}}
#InfoPanel {{
    background: {c['surface_rgba']};
    border-left: 1px solid {c['border_rgba']};
}}
#InfoCard {{
    background: {c['base_rgba']};
    border: 1px solid {c['border_rgba']};
    border-radius: {c['radius_lg']};
}}
#InfoTitle {{
    font-size: 14px;
    font-weight: 600;
    color: {c['text']};
}}
#InfoKey {{
    color: {c['faint']};
}}
#SectionTitle {{
    font-weight: 600;
    font-size: 13px;
    color: {c['glow']};
    padding-top: 6px;
}}
#Hint {{
    color: {c['muted']};
}}
#Warning {{
    color: {c['warn']};
}}
#Error {{
    color: {c['error']};
}}
#FloatingLauncher {{
    background: {c['surface']};
    border: 1px solid {c['border_strong']};
    border-radius: {c['radius_lg']};
}}
#FloatingLauncherInput {{
    background: {c['base']};
    border: 1px solid {c['border_rgba']};
    border-radius: {c['radius']};
    padding: 8px 12px;
    font-size: 14px;
    color: {c['text']};
}}
#FloatingLauncherInput:focus {{
    border-color: {c['accent']};
}}
#TerminalDrawer {{
    background: {c['window']};
    border-top: 1px solid {c['border_strong']};
}}
#TerminalOutput {{
    background: {c['base']};
    color: {c['text']};
    border: none;
    font-family: "JetBrains Mono", "Fira Code", monospace;
    font-size: 12px;
}}
#TimelineBar {{
    background: {c['surface_rgba']};
    border-top: 1px solid {c['border_rgba']};
    padding: 4px 10px;
}}
#CanvasToolbar {{
    background: {c['surface_rgba']};
    border-bottom: 1px solid {c['border_rgba']};
    padding: 4px 8px;
}}
#GitBadge {{
    color: {c['gold']};
    font-weight: 600;
    padding: 0 8px;
}}
QTabBar::tab {{
    padding: 6px 14px;
    margin: 2px 2px 0 2px;
    border: 1px solid transparent;
    border-bottom: none;
    border-top-left-radius: {c['radius_sm']};
    border-top-right-radius: {c['radius_sm']};
    color: {c['muted']};
    background: transparent;
}}
QTabBar::tab:selected {{
    background: {c['surface_rgba']};
    border-color: {c['border_rgba']};
    color: {c['glow']};
}}
QTabBar::tab:hover:!selected {{
    color: {c['text']};
    background: {c['accent_soft_rgba']};
}}
QTabWidget::pane {{
    border: none;
    border-top: 1px solid {c['border_rgba']};
}}
QStatusBar {{
    background: {c['window_rgba']};
    border-top: 1px solid {c['border_rgba']};
    color: {c['muted']};
}}
QStatusBar::item {{
    border: none;
}}
QProgressBar {{
    border: 1px solid {c['border_rgba']};
    border-radius: 6px;
    background: {c['base']};
    text-align: center;
    height: 12px;
}}
QProgressBar::chunk {{
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 {c['accent']}, stop:1 {c['glow']});
    border-radius: 5px;
}}
QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox, QKeySequenceEdit, QPlainTextEdit {{
    border: 1px solid {c['border_rgba']};
    border-radius: {c['radius_sm']};
    padding: 5px 8px;
    background: {c['base_rgba']};
    color: {c['text']};
}}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QKeySequenceEdit:focus, QPlainTextEdit:focus {{
    border-color: {c['accent']};
}}
QPushButton {{
    border: 1px solid {c['border_rgba']};
    border-radius: {c['radius_sm']};
    padding: 5px 14px;
    background: {c['button_rgba']};
    color: {c['text']};
}}
QPushButton:hover {{
    border-color: {c['accent']};
    background: {c['accent_soft_rgba']};
}}
QPushButton:default {{
    border-color: {c['accent']};
    color: {c['glow']};
}}
QPushButton:disabled {{
    color: {c['faint']};
}}
QMenu {{
    background: {c['surface']};
    border: 1px solid {c['border_strong']};
    border-radius: {c['radius']};
    padding: 5px;
}}
QMenu::item {{
    padding: 6px 26px 6px 12px;
    border-radius: 6px;
}}
QMenu::item:selected {{
    background: {c['highlight_rgba']};
    color: {c['glow']};
}}
QMenu::separator {{
    height: 1px;
    background: {c['border_rgba']};
    margin: 4px 8px;
}}
QHeaderView::section {{
    background: {c['surface_rgba']};
    border: none;
    border-right: 1px solid {c['border_rgba']};
    border-bottom: 1px solid {c['border_rgba']};
    padding: 5px 8px;
    color: {c['muted']};
}}
QToolTip {{
    background: {c['tooltip']};
    color: {c['text']};
    border: 1px solid {c['border_strong']};
    border-radius: 6px;
    padding: 5px 8px;
}}
QSlider::groove:horizontal {{
    height: 4px;
    background: {c['border_rgba']};
    border-radius: 2px;
}}
QSlider::handle:horizontal {{
    background: {c['accent']};
    border: 1px solid {c['glow']};
    width: 12px;
    height: 12px;
    margin: -4px 0;
    border-radius: 6px;
}}
QSlider::sub-page:horizontal {{
    background: {c['accent']};
    border-radius: 2px;
}}
QScrollBar:vertical {{
    width: 10px;
    background: transparent;
    margin: 0;
}}
QScrollBar:horizontal {{
    height: 10px;
    background: transparent;
    margin: 0;
}}
QScrollBar::handle {{
    background: {c['border_rgba']};
    border-radius: 4px;
    margin: 2px;
    min-height: 24px;
    min-width: 24px;
}}
QScrollBar::handle:hover {{
    background: {c['accent']};
}}
QScrollBar::add-line, QScrollBar::sub-line {{
    width: 0;
    height: 0;
}}
QScrollBar::add-page, QScrollBar::sub-page {{
    background: transparent;
}}
"""
    if isinstance(theme, dict):
        # Rice Studio: fonts + spacing on top of the colour rules
        from aether import rice as rice_mod
        qss += rice_mod.extra_qss(theme)
    return qss


def write_theme_qss(theme: str | dict[str, Any], glass_opacity: float | None = None,
                    overwrite: bool = False) -> str:
    """Write ``~/.config/aether/theme.qss`` from tokens and return its contents."""
    path = theme_qss_path()
    qss = stylesheet(theme, glass_opacity=glass_opacity)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if overwrite or not os.path.exists(path):
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(qss)
            os.replace(tmp, path)
        else:
            with open(path, encoding="utf-8") as fh:
                return fh.read()
    except OSError as exc:
        log.debug("could not write/read theme.qss: %s", exc)
    return qss


def load_active_qss(theme: str | dict[str, Any], glass_opacity: float | None = None) -> str:
    """Ensure ``theme.qss`` exists and return the active QSS text."""
    return write_theme_qss(theme, glass_opacity=glass_opacity, overwrite=False)


# =========================================================================== live animations


def fade_widget(widget: QWidget, show: bool, duration_ms: int = 160) -> None:
    """Smooth, lightweight opacity transition using QPropertyAnimation."""
    eff = widget.graphicsEffect()
    if not isinstance(eff, QGraphicsOpacityEffect):
        eff = QGraphicsOpacityEffect(widget)
        widget.setGraphicsEffect(eff)
    anim = getattr(widget, "_aether_fade_anim", None)
    if anim is not None:
        anim.stop()
    if show:
        eff.setOpacity(0.0)
        widget.show()
    anim = QPropertyAnimation(eff, b"opacity", widget)
    anim.setDuration(duration_ms)
    anim.setEasingCurve(QEasingCurve.Type.OutCubic)
    anim.setStartValue(0.0 if show else eff.opacity())
    anim.setEndValue(1.0 if show else 0.0)
    if not show:
        anim.finished.connect(widget.hide)
    widget._aether_fade_anim = anim
    anim.start()


def animate_height(widget: QWidget, target_height: int, duration_ms: int = 180,
                   on_done=None) -> None:
    """Smooth drawer height animation."""
    anim = getattr(widget, "_aether_height_anim", None)
    if anim is not None:
        anim.stop()
    if target_height > 0:
        widget.show()
    anim = QPropertyAnimation(widget, b"maximumHeight", widget)
    anim.setDuration(duration_ms)
    anim.setEasingCurve(QEasingCurve.Type.OutCubic)
    anim.setStartValue(widget.height() if widget.isVisible() else 0)
    anim.setEndValue(target_height)
    if target_height == 0:
        anim.finished.connect(widget.hide)
    if on_done is not None:
        anim.finished.connect(on_done)
    widget._aether_height_anim = anim
    anim.start()


# =========================================================================== live watchdog ricing


class ThemeWatcher(QObject):
    """Watches ``~/.config/aether/theme.qss`` and ``config.json`` for live hot-reload."""

    qss_changed = pyqtSignal(str)
    config_changed = pyqtSignal()
    _fs_event = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._observer = None
        self._qss_timer = QTimer(self)
        self._qss_timer.setSingleShot(True)
        self._qss_timer.setInterval(120)
        self._qss_timer.timeout.connect(self._emit_qss)
        self._cfg_timer = QTimer(self)
        self._cfg_timer.setSingleShot(True)
        self._cfg_timer.setInterval(150)
        self._cfg_timer.timeout.connect(self.config_changed.emit)
        self._fs_event.connect(self._on_fs_event_main)
        self._lock = threading.Lock()

    def start(self) -> None:
        cfg_dir = _config_dir()
        os.makedirs(cfg_dir, exist_ok=True)
        try:
            from watchdog.events import FileSystemEventHandler
            from watchdog.observers import Observer

            watcher = self

            class _Handler(FileSystemEventHandler):
                def on_modified(self, event):
                    if not event.is_directory:
                        watcher._fs_event.emit(event.src_path)

                def on_created(self, event):
                    if not event.is_directory:
                        watcher._fs_event.emit(event.src_path)

                def on_moved(self, event):
                    if not event.is_directory:
                        watcher._fs_event.emit(event.dest_path)

            obs = Observer()
            obs.schedule(_Handler(), cfg_dir, recursive=False)
            obs.daemon = True
            obs.start()
            self._observer = obs
        except Exception as exc:  # noqa: BLE001
            log.debug("watchdog theme watcher unavailable: %s", exc)

    def stop(self) -> None:
        with self._lock:
            if self._observer is not None:
                try:
                    self._observer.stop()
                    self._observer.join(timeout=1.5)
                except Exception:  # noqa: BLE001
                    pass
                self._observer = None

    def _on_fs_event_main(self, path: str) -> None:
        name = os.path.basename(path)
        if name == "theme.qss":
            self._qss_timer.start()
        elif name == "config.json":
            self._cfg_timer.start()

    def _emit_qss(self) -> None:
        p = theme_qss_path()
        try:
            with open(p, encoding="utf-8") as fh:
                self.qss_changed.emit(fh.read())
        except OSError:
            pass


try:
    from pygments.style import Style
    from pygments.token import Comment, Error, Generic, Keyword, Name, Number, Operator, Punctuation, String, Token

    def pygments_style(theme: str | dict[str, Any]):
        dark = is_dark(theme)
        c = colors(theme)

        class AetherCode(Style):
            name = "aether-" + ("dark" if dark else "light")
            background_color = c["base"]
            highlight_color = c["highlight"] if dark else "#d9f0f4"
            line_number_color = "#4f5964" if dark else "#a3abb3"
            line_number_background_color = "transparent"
            styles = {
                Token: "#d4dae0" if dark else "#24292f",
                Comment: "italic " + ("#6f7c88" if dark else "#6e7781"),
                Keyword: "#80d8ff" if dark else "#0550ae",
                Keyword.Constant: "#ffca28" if dark else "#953800",
                Keyword.Type: "#00bcd4" if dark else "#0a7f8c",
                Name.Function: "#80d8ff" if dark else "#8250df",
                Name.Class: "bold " + ("#ffca28" if dark else "#953800"),
                Name.Builtin: "#00bcd4" if dark else "#0a7f8c",
                Name.Decorator: "#ffca28" if dark else "#953800",
                Name.Tag: "#80d8ff" if dark else "#116329",
                Name.Attribute: "#00bcd4" if dark else "#0550ae",
                String: "#9fd49f" if dark else "#0a3069",
                Number: "#f5a97f" if dark else "#953800",
                Operator: "#9fb4c8" if dark else "#cf222e",
                Punctuation: "#8a96a3" if dark else "#57606a",
                Generic.Heading: "bold " + ("#80d8ff" if dark else "#0550ae"),
                Generic.Subheading: "bold " + ("#00bcd4" if dark else "#0a7f8c"),
                Generic.Inserted: "#9fd49f" if dark else "#116329",
                Generic.Deleted: "#ef6b73" if dark else "#82071e",
                Error: "#ef6b73" if dark else "#cf222e",
            }

        return AetherCode

    HAVE_PYGMENTS = True
except ImportError:  # pragma: no cover
    HAVE_PYGMENTS = False

    def pygments_style(theme: str | dict[str, Any]):
        return None
