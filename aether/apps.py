"""Installed applications (freedesktop .desktop files) and MIME associations.

Implements the parts of the Desktop Entry and MIME Applications Associations specs a
file manager needs: listing apps for a MIME type, the default app, launching with
field codes (%f %F %u %U), and setting a new default in ``~/.config/mimeapps.list``.
"""

from __future__ import annotations

import configparser
import logging
import os
import shlex
import shutil
import subprocess
from dataclasses import dataclass, field
from urllib.parse import quote

log = logging.getLogger(__name__)


def _data_dirs() -> list[str]:
    home = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    dirs = os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share"
    out = [home] + [d for d in dirs.split(":") if d]
    flatpak = [os.path.expanduser("~/.local/share/flatpak/exports/share"), "/var/lib/flatpak/exports/share"]
    return list(dict.fromkeys(out + flatpak))


def _config_dirs() -> list[str]:
    home = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    dirs = os.environ.get("XDG_CONFIG_DIRS") or "/etc/xdg"
    return [home] + [d for d in dirs.split(":") if d]


def _desktops() -> list[str]:
    return [d.lower() for d in (os.environ.get("XDG_CURRENT_DESKTOP") or "").split(":") if d]


@dataclass
class DesktopApp:
    id: str                      # e.g. org.kde.okular.desktop
    name: str
    exec: str
    icon: str = ""
    terminal: bool = False
    mime_types: list[str] = field(default_factory=list)
    no_display: bool = False
    path: str = ""
    generic_name: str = ""

    def argv(self, files: list[str]) -> list[str]:
        """Expand the Exec line for *files* (may return several argvs via launch())."""
        try:
            parts = shlex.split(self.exec)
        except ValueError:
            parts = self.exec.split()
        out: list[str] = []
        used = False
        for p in parts:
            if p in ("%f", "%u"):
                if files:
                    out.append(files[0] if p == "%f" else _uri(files[0]))
                used = True
            elif p in ("%F", "%U"):
                out.extend(files if p == "%F" else [_uri(f) for f in files])
                used = True
            elif p == "%i":
                if self.icon:
                    out += ["--icon", self.icon]
            elif p == "%c":
                out.append(self.name)
            elif p == "%k":
                out.append(self.path)
            elif p in ("%d", "%D", "%n", "%N", "%v", "%m"):
                continue
            else:
                out.append(p.replace("%%", "%"))
        if not used and files:
            out.extend(files)
        return out

    @property
    def accepts_multiple(self) -> bool:
        return "%F" in self.exec or "%U" in self.exec


def _uri(path: str) -> str:
    return "file://" + quote(os.path.abspath(path))


def parse_desktop_file(path: str, app_id: str) -> DesktopApp | None:
    cp = configparser.RawConfigParser(interpolation=None, strict=False)
    cp.optionxform = str  # keep key case
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            cp.read_file(fh)
    except (OSError, configparser.Error):
        return None
    if not cp.has_section("Desktop Entry"):
        return None
    e = cp["Desktop Entry"]
    if e.get("Type", "Application") != "Application" or e.get("Hidden", "false").lower() == "true":
        return None
    exec_line = e.get("Exec", "").strip()
    if not exec_line:
        return None
    try_exec = e.get("TryExec", "").strip()
    if try_exec and not shutil.which(try_exec):
        return None
    only = [d.lower() for d in e.get("OnlyShowIn", "").split(";") if d]
    not_in = [d.lower() for d in e.get("NotShowIn", "").split(";") if d]
    desk = _desktops()
    hidden = bool(only and not set(only) & set(desk)) or bool(set(not_in) & set(desk))
    return DesktopApp(
        id=app_id, name=e.get("Name", app_id.removesuffix(".desktop")), exec=exec_line, icon=e.get("Icon", ""),
        terminal=e.get("Terminal", "false").lower() == "true",
        mime_types=[m for m in e.get("MimeType", "").split(";") if m],
        no_display=e.get("NoDisplay", "false").lower() == "true" or hidden, path=path,
        generic_name=e.get("GenericName", ""),
    )


class AppRegistry:
    """Scans .desktop files once (call reload() after installs)."""

    def __init__(self):
        self.apps: dict[str, DesktopApp] = {}
        self.reload()

    def reload(self) -> None:
        apps: dict[str, DesktopApp] = {}
        for base in _data_dirs():
            root = os.path.join(base, "applications")
            if not os.path.isdir(root):
                continue
            for dirpath, _dirs, files in os.walk(root):
                for f in files:
                    if not f.endswith(".desktop"):
                        continue
                    rel = os.path.relpath(os.path.join(dirpath, f), root)
                    app_id = rel.replace(os.sep, "-")
                    if app_id in apps:  # earlier dirs take precedence
                        continue
                    app = parse_desktop_file(os.path.join(dirpath, f), app_id)
                    if app:
                        apps[app_id] = app
        self.apps = apps
        self._assoc = self._read_mimeapps()

    def _read_mimeapps(self) -> dict[str, dict[str, list[str]]]:
        """Merged [Default Applications] / [Added Associations] / [Removed Associations]."""
        result = {"default": {}, "added": {}, "removed": {}}
        files = []
        desk = _desktops()
        for d in _config_dirs():
            files += [os.path.join(d, f"{x}-mimeapps.list") for x in desk] + [os.path.join(d, "mimeapps.list")]
        for d in _data_dirs():
            files += [os.path.join(d, "applications", f"{x}-mimeapps.list") for x in desk]
            files.append(os.path.join(d, "applications", "mimeapps.list"))
        sections = {"Default Applications": "default", "Added Associations": "added",
                    "Removed Associations": "removed"}
        for path in files:
            cp = configparser.RawConfigParser(interpolation=None, strict=False)
            cp.optionxform = str
            try:
                with open(path, encoding="utf-8", errors="replace") as fh:
                    cp.read_file(fh)
            except (OSError, configparser.Error):
                continue
            for sec, key in sections.items():
                if not cp.has_section(sec):
                    continue
                for mime, value in cp[sec].items():
                    ids = [v for v in value.split(";") if v]
                    bucket = result[key].setdefault(mime, [])
                    bucket.extend(i for i in ids if i not in bucket)
        return result

    def for_mime(self, mimes: list[str]) -> list[DesktopApp]:
        """Apps that can open any of *mimes* (most specific first), default first."""
        seen, out = set(), []
        default = self.default_for(mimes)
        if default:
            out.append(default)
            seen.add(default.id)
        for mime in mimes:
            removed = set(self._assoc["removed"].get(mime, []))
            for app_id in self._assoc["added"].get(mime, []):
                app = self.apps.get(app_id)
                if app and app_id not in seen and app_id not in removed:
                    out.append(app)
                    seen.add(app_id)
            for app in sorted(self.apps.values(), key=lambda a: a.name.lower()):
                if app.id in seen or app.id in removed or mime not in app.mime_types:
                    continue
                out.append(app)
                seen.add(app.id)
        return out

    def default_for(self, mimes: list[str]) -> DesktopApp | None:
        for mime in mimes:
            for app_id in self._assoc["default"].get(mime, []):
                app = self.apps.get(app_id)
                if app:
                    return app
        # spec fallback: most preferred "added" association, then any app supporting the type
        for mime in mimes:
            for app_id in self._assoc["added"].get(mime, []):
                if app_id in self.apps:
                    return self.apps[app_id]
        return None

    def visible(self) -> list[DesktopApp]:
        return sorted((a for a in self.apps.values() if not a.no_display), key=lambda a: a.name.lower())

    def set_default(self, app: DesktopApp, mime: str) -> None:
        """Make *app* the default for *mime* in ~/.config/mimeapps.list."""
        if shutil.which("xdg-mime"):
            proc = subprocess.run(["xdg-mime", "default", app.id, mime], capture_output=True, timeout=10)
            if proc.returncode == 0:
                self._assoc = self._read_mimeapps()
                return
        path = os.path.join(_config_dirs()[0], "mimeapps.list")
        cp = configparser.RawConfigParser(interpolation=None, strict=False)
        cp.optionxform = str
        if os.path.exists(path):
            with open(path, encoding="utf-8", errors="replace") as fh:
                cp.read_file(fh)
        if not cp.has_section("Default Applications"):
            cp.add_section("Default Applications")
        cp["Default Applications"][mime] = app.id + ";"
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            cp.write(fh, space_around_delimiters=False)
        os.replace(tmp, path)
        self._assoc = self._read_mimeapps()


def launch(app: DesktopApp, files: list[str], terminal_argv: list[str] | None = None,
           cwd: str | None = None) -> None:
    """Start *app* detached. Apps without %F/%U get one process per file."""
    batches = [files] if app.accepts_multiple or len(files) <= 1 else [[f] for f in files]
    for batch in batches:
        argv = app.argv(batch)
        if app.terminal and terminal_argv:
            argv = terminal_argv + argv
        if not argv or not shutil.which(argv[0]):
            raise FileNotFoundError(f"{argv[0] if argv else app.exec} is not installed")
        subprocess.Popen(argv, cwd=cwd if cwd and os.path.isdir(cwd) else None, start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def launch_command(command: str, files: list[str], cwd: str | None = None) -> None:
    """Run a custom 'Open with' command; %f/%F placeholders or the files appended."""
    parts = shlex.split(command)
    if not parts:
        raise ValueError("Empty command")
    app = DesktopApp(id="custom", name=parts[0], exec=command)
    launch(app, files, cwd=cwd)
