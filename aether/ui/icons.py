"""Icon theme detection, themed icons with sensible fallbacks, and the app logo."""

from __future__ import annotations

import configparser
import logging
import os
import subprocess

from PyQt6.QtGui import QIcon
from PyQt6.QtWidgets import QApplication, QStyle

log = logging.getLogger(__name__)

ASSETS = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "assets")

# themed name -> QStyle fallback (keeps the UI usable without any icon theme installed)
FALLBACKS = {
    "go-previous": "SP_ArrowBack", "go-next": "SP_ArrowForward", "go-up": "SP_ArrowUp",
    "go-home": "SP_DirHomeIcon", "folder": "SP_DirIcon", "folder-new": "SP_FileDialogNewFolder",
    "user-trash": "SP_TrashIcon", "edit-delete": "SP_TrashIcon", "view-refresh": "SP_BrowserReload",
    "view-list-details": "SP_FileDialogDetailedView", "view-list-icons": "SP_FileDialogListView",
    "view-list-text": "SP_FileDialogListView", "drive-harddisk": "SP_DriveHDIcon",
    "drive-removable-media": "SP_DriveFDIcon", "drive-removable-media-usb": "SP_DriveFDIcon",
    "media-optical": "SP_DriveCDIcon", "folder-remote": "SP_DriveNetIcon", "document-properties":
    "SP_FileDialogInfoView", "help-about": "SP_MessageBoxInformation", "dialog-warning": "SP_MessageBoxWarning",
    "dialog-error": "SP_MessageBoxCritical", "text-x-generic": "SP_FileIcon", "media-eject": "SP_ArrowUp",
    "computer": "SP_ComputerIcon", "edit-find": "SP_FileDialogContentsView", "document-open": "SP_DialogOpenButton",
    "dialog-ok": "SP_DialogOkButton", "dialog-cancel": "SP_DialogCancelButton", "folder-root": "SP_DriveHDIcon",
}


def _theme_dirs() -> list[str]:
    dirs = list(QIcon.themeSearchPaths()) + [os.path.expanduser("~/.local/share/icons"),
                                               os.path.expanduser("~/.icons"), "/usr/share/icons"]
    return list(dict.fromkeys(d for d in dirs if d and not d.startswith(":")))


def theme_exists(name: str) -> bool:
    return bool(name) and any(os.path.exists(os.path.join(d, name, "index.theme")) for d in _theme_dirs())


def installed_themes() -> list[str]:
    found = set()
    for d in _theme_dirs():
        try:
            for name in os.listdir(d):
                if os.path.exists(os.path.join(d, name, "index.theme")) and \
                        not name.lower().startswith(("default", "hicolor", "locolor")) and \
                        not os.path.exists(os.path.join(d, name, "cursors")):
                    found.add(name)
        except OSError:
            continue
    return sorted(found, key=str.lower)


def _desktop_icon_theme() -> str:
    # KDE
    kg = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "kdeglobals")
    cp = configparser.RawConfigParser(strict=False)
    try:
        cp.read(kg, encoding="utf-8")
        if cp.has_option("Icons", "Theme"):
            return cp.get("Icons", "Theme")
    except configparser.Error:
        pass
    # GTK settings.ini (used by most wlroots/Hyprland setups through nwg-look / lxappearance)
    for ver in ("gtk-4.0", "gtk-3.0"):
        ini = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), ver, "settings.ini")
        cp = configparser.RawConfigParser(strict=False)
        try:
            cp.read(ini, encoding="utf-8")
            if cp.has_option("Settings", "gtk-icon-theme-name"):
                return cp.get("Settings", "gtk-icon-theme-name").strip().strip('"')
        except configparser.Error:
            pass
    try:
        out = subprocess.run(["gsettings", "get", "org.gnome.desktop.interface", "icon-theme"],
                             capture_output=True, text=True, timeout=2)
        if out.returncode == 0:
            return out.stdout.strip().strip("'")
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


def setup_icon_theme(preferred: str = "", dark: bool = True) -> str:
    """Pick an icon theme: the configured one, the desktop's, or a good installed default."""
    candidates = [preferred, QIcon.themeName() if QIcon.themeName() not in ("", "hicolor") else "",
                  _desktop_icon_theme(),
                  "Papirus-Dark" if dark else "Papirus", "Papirus", "breeze-dark" if dark else "breeze", "breeze",
                  "Adwaita", "Tela", "elementary", "Numix"]
    for cand in candidates:
        if cand and theme_exists(cand):
            QIcon.setThemeName(cand)
            QIcon.setFallbackThemeName("hicolor" if cand != "Adwaita" else "hicolor")
            log.info("icon theme: %s", cand)
            return cand
    log.warning("no icon theme found; install papirus-icon-theme or breeze-icons for the best look")
    return ""


def icon(name: str) -> QIcon:
    ic = QIcon.fromTheme(name)
    if not ic.isNull():
        return ic
    sp = FALLBACKS.get(name)
    if sp:
        app = QApplication.instance()
        if app is not None:
            return app.style().standardIcon(getattr(QStyle.StandardPixmap, sp))
    return QIcon()


def app_icon() -> QIcon:
    ic = QIcon()
    svg = os.path.join(ASSETS, "aether.svg")
    if os.path.exists(svg):
        ic.addFile(svg)
    for size in (16, 24, 32, 48, 64, 128, 256, 512):
        png = os.path.join(ASSETS, "icons", f"aether-{size}.png")
        if os.path.exists(png):
            ic.addFile(png)
    if ic.isNull():
        ic = QIcon.fromTheme("aether", QIcon.fromTheme("system-file-manager"))
    return ic
