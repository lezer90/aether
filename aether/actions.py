"""Quick actions / command palette and desktop launch helpers.

Anything typed after ``>`` in the search bar is routed here::

    >sh <command>        run a shell command and show its output   (aliases: >! >$)
    >code [project]      open a project folder in VSCodium         (alias: >codium)
    >open <path>         open a file or folder with the default app
    >reindex [full]      incremental re-index, or force re-embedding everything
    >watcher on|off      toggle the file watcher
    >clipboard on|off    toggle the clipboard listener
    >daemon start|stop   start / stop all background indexing
    >config              open config.json in your editor
    >help                list commands

:class:`ActionRouter.suggest` never blocks or touches the network; running an action
may block and is meant to be called from a worker thread.
"""

from __future__ import annotations

import logging
import os
import shlex
import shutil
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover
    from aether.daemon import AetherDaemon

log = logging.getLogger(__name__)

PREFIX = ">"
PROJECT_MARKERS = (".git", "package.json", "pyproject.toml", "setup.py", "Cargo.toml", "go.mod",
                   "CMakeLists.txt", "Makefile", "meson.build", "pom.xml", "build.gradle", "flake.nix",
                   "composer.json", "Gemfile", "deno.json", ".vscode")
MAX_OUTPUT = 100_000


# =========================================================================== launching

GOTO_EDITORS = {"codium", "code", "code-oss", "vscodium", "code-insiders", "cursor"}
COLON_EDITORS = {"subl", "sublime_text", "zed", "zeditor", "lapce"}
PLUS_GUI_EDITORS = {"gedit", "gnome-text-editor", "mousepad", "pluma", "xed", "gvim", "emacs", "neovide"}
KATE_LIKE = {"kate", "kwrite"}
TERMINAL_EDITORS = {"nvim", "vim", "vi", "nano", "hx", "helix", "micro", "kak", "emacsclient", "ne", "joe", "mg"}
TERMINALS: dict[str, list[str]] = {
    "foot": [], "kitty": [], "alacritty": ["-e"], "wezterm": ["start", "--"], "ghostty": ["-e"],
    "konsole": ["-e"], "gnome-terminal": ["--"], "kgx": ["--"], "xfce4-terminal": ["-x"],
    "tilix": ["-e"], "terminator": ["-x"], "st": ["-e"], "urxvt": ["-e"], "xterm": ["-e"],
}


class LaunchError(Exception):
    pass


def _home() -> str:
    home = os.path.expanduser("~")
    return home if os.path.isdir(home) else "/"


def spawn_detached(argv: list[str], cwd: str | None = None) -> None:
    """Start a GUI program fully detached from Aether (survives Aether exiting)."""
    if not argv or not shutil.which(argv[0]):
        raise LaunchError(f"'{argv[0] if argv else '?'}' not found in PATH")
    try:
        subprocess.Popen(argv, cwd=cwd if cwd and os.path.isdir(cwd) else _home(), start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as exc:
        raise LaunchError(f"{argv[0]}: {exc.strerror or exc}") from exc


def find_terminal(configured: str = "") -> list[str] | None:
    for cand in (configured, os.environ.get("TERMINAL", "")):
        if cand:
            argv = shlex.split(cand)
            if argv and shutil.which(argv[0]):
                name = os.path.basename(argv[0])
                return argv + (TERMINALS.get(name, ["-e"]) if len(argv) == 1 else [])
    for name, exec_args in TERMINALS.items():
        if shutil.which(name):
            return [name, *exec_args]
    return None


def editor_argv(cfg, path: str, line: int | None = None) -> list[str]:
    """Work out how to open *path* at *line* - GUI editors directly, terminal editors in a terminal."""
    line = line if line and line > 0 else None
    candidates = [cfg.get("editor_cmd", ""), cfg.get("editor", ""),
                  os.environ.get("VISUAL", ""), os.environ.get("EDITOR", "")]
    for cand in candidates:
        if not cand.strip():
            continue
        try:
            argv = shlex.split(cand)
        except ValueError:
            continue
        if not argv or not shutil.which(argv[0]):
            continue
        name = os.path.basename(argv[0])
        if name in GOTO_EDITORS:
            return [*argv, "--goto", f"{path}:{line or 1}"]
        if name in COLON_EDITORS:
            return [*argv, f"{path}:{line}" if line else path]
        if name in KATE_LIKE:
            return [*argv, "--line", str(line or 1), path]
        if name in PLUS_GUI_EDITORS:
            return [*argv, f"+{line}", path] if line else [*argv, path]
        if name in TERMINAL_EDITORS:
            term = find_terminal(cfg.get("terminal", ""))
            if term is None:
                continue  # no terminal emulator - try the next option
            if name in ("hx", "helix"):
                return [*term, *argv, f"{path}:{line}" if line else path]
            return [*term, *argv, f"+{line}", path] if line else [*term, *argv, path]
        return [*argv, path]  # unknown editor: just hand it the file
    for name in ("codium", "code"):
        if shutil.which(name):
            return [name, "--goto", f"{path}:{line or 1}"]
    return ["xdg-open", path]


def open_file(cfg, path: str, line: int | None = None) -> str:
    """Open a search hit. PDFs and other documents go to the default app."""
    if not os.path.exists(path):
        raise LaunchError(f"{path} no longer exists")
    if path.lower().endswith((".pdf", ".epub", ".odt", ".docx")):
        argv = ["xdg-open", path]
    else:
        argv = editor_argv(cfg, path, line)
    spawn_detached(argv, cwd=os.path.dirname(path))
    return " ".join(shlex.quote(a) for a in argv)


def open_in_codium(path: str) -> None:
    for name in ("codium", "code"):
        if shutil.which(name):
            spawn_detached([name, path], cwd=path)
            return
    raise LaunchError("VSCodium (codium) is not installed")


# =========================================================================== router


@dataclass
class ActionResult:
    ok: bool
    message: str
    output: str = ""


@dataclass
class Action:
    title: str                      # shown in bold
    subtitle: str                   # dim second line
    completion: str                 # text placed in the search bar when Tab-completed
    run: Callable[[], ActionResult] | None = None   # None = needs more input
    kind: str = "action"            # action | project | shell | info


def _fuzzy(query: str, text: str) -> float | None:
    q, t = query.lower(), text.lower()
    if not q:
        return 0.0
    i = t.find(q)
    if i >= 0:
        return 100.0 - i - len(t) * 0.1 + (20 if i == 0 else 0)
    pos, score = -1, 0.0
    for c in q:
        pos = t.find(c, pos + 1)
        if pos < 0:
            return None
        score += 1
    return score - len(t) * 0.1


class ActionRouter:
    def __init__(self, cfg, daemon_getter: Callable[[], "AetherDaemon | None"]):
        self.cfg = cfg
        self.daemon = daemon_getter
        self._projects: list[str] = []
        self._projects_time = 0.0
        self.commands: list[tuple[str, str, str]] = [
            ("sh", "<command>", "Run a shell command and show its output (end with & to detach)"),
            ("code", "[project]", "Open a project folder in VSCodium"),
            ("open", "<path>", "Open a file or folder with the default application"),
            ("reindex", "[full]", "Re-index changed files; 'full' re-embeds everything"),
            ("watcher", "on|off", "Toggle the background file watcher"),
            ("clipboard", "on|off", "Toggle the clipboard listener"),
            ("daemon", "start|stop", "Start or stop all background indexing"),
            ("config", "", "Open config.json in your editor"),
            ("help", "", "List available commands"),
        ]
        self.aliases = {"!": "sh", "$": "sh", "shell": "sh", "run": "sh", "codium": "code",
                        "vscode": "code", "index": "reindex", "watch": "watcher", "clip": "clipboard"}

    # ------------------------------------------------------------------ parsing
    @staticmethod
    def is_command(text: str) -> bool:
        return text.lstrip().startswith(PREFIX)

    def _split(self, text: str) -> tuple[str, str]:
        body = text.lstrip()[len(PREFIX):] if self.is_command(text) else text.lstrip()
        body = body.lstrip()
        if body[:1] in ("!", "$"):
            return "sh", body[1:].strip()
        name, _, arg = body.partition(" ")
        name = name.lower()
        return self.aliases.get(name, name), arg.strip()

    # ------------------------------------------------------------------ projects
    def projects(self) -> list[str]:
        if time.monotonic() - self._projects_time < 30 and self._projects:
            return self._projects
        found: list[str] = []
        roots = [*self.cfg.watch_dirs, self.cfg.notes_dir]
        for root in roots:
            if not os.path.isdir(root):
                continue
            if any(os.path.exists(os.path.join(root, m)) for m in PROJECT_MARKERS):
                found.append(root)
            try:
                children = sorted(e.path for e in os.scandir(root) if e.is_dir() and not e.name.startswith("."))
            except OSError:
                continue
            for child in children:
                if any(os.path.exists(os.path.join(child, m)) for m in PROJECT_MARKERS):
                    found.append(child)
        self._projects = list(dict.fromkeys(found))
        self._projects_time = time.monotonic()
        return self._projects

    # ------------------------------------------------------------------ suggestions
    def suggest(self, text: str) -> list[Action]:
        """Suggestions for the current input (with or without the leading '>')."""
        name, arg = self._split(text)
        if not name:
            return self._command_list("")
        if name == "sh":
            if not arg:
                return [Action("Run shell command", "Type a command after >sh", ">sh ", None, "shell")]
            return [Action(f"$ {arg}", "Enter to run" + (" detached" if arg.endswith("&") else
                                                         f" (timeout {self.cfg.shell_timeout_s}s)"),
                           f">sh {arg}", lambda a=arg: self.run_shell(a), "shell")]
        if name == "code":
            return self._project_actions(arg)
        if name == "open":
            if not arg:
                return [Action("Open path", "Type a file or folder path", ">open ", None)]
            path = os.path.expanduser(arg)
            return [Action(f"Open {arg}", path, f">open {arg}", lambda p=path: self._open_path(p))]
        if name == "reindex":
            full = arg.lower() in ("full", "force", "all")
            return [
                Action("Re-index changed files", "Scan watch_dirs and notes_dir, embed what changed",
                       ">reindex", lambda: self._reindex(False)),
                Action("Full re-index", "Re-embed every file (slow)", ">reindex full", lambda: self._reindex(True)),
            ][::-1 if full else 1]
        if name in ("watcher", "clipboard", "daemon"):
            return self._toggle_actions(name, arg.lower())
        if name == "config":
            return [Action("Open config.json", self.cfg.path, ">config", self._open_config)]
        if name == "help":
            return self._command_list("")
        # partial command name -> filter the command list
        return self._command_list(name)

    def _command_list(self, partial: str) -> list[Action]:
        scored = []
        for cmd, args, desc in self.commands:
            s = _fuzzy(partial, cmd)
            if s is not None:
                scored.append((s, cmd, args, desc))
        scored.sort(key=lambda x: -x[0])
        out = []
        for _s, cmd, args, desc in scored:
            runner = None
            if cmd in ("config", "help") or (cmd == "reindex"):
                runner = self.suggest(f">{cmd}")[0].run if cmd != "help" else None
            kind = "info" if runner is None else "action"
            out.append(Action(f">{cmd} {args}".rstrip(), desc, f">{cmd} ", runner, kind))
        return out

    def _project_actions(self, query: str) -> list[Action]:
        projects = self.projects()
        scored = []
        for p in projects:
            s = _fuzzy(query, os.path.basename(p)) if query else 0.0
            if s is None and query:
                s = _fuzzy(query, p)
                s = None if s is None else s - 50
            if s is not None:
                scored.append((s, p))
        scored.sort(key=lambda x: (-x[0], x[1]))
        actions = [Action(os.path.basename(p) or p, p, f">code {os.path.basename(p)}",
                          lambda p=p: self._codium(p), "project") for _s, p in scored[:50]]
        if query and os.path.isdir(os.path.expanduser(query)):
            path = os.path.abspath(os.path.expanduser(query))
            run = lambda p=path: self._codium(p)  # noqa: E731
            actions.insert(0, Action(f"Open {query}", path, f">code {query}", run, "project"))
        if not actions:
            hint = "no projects found in watch_dirs" if not query else f"no project matches '{query}'"
            actions.append(Action("No matching project", hint, ">code ", None, "info"))
        return actions

    def _toggle_actions(self, name: str, arg: str) -> list[Action]:
        daemon = self.daemon()
        if name == "daemon":
            running = bool(daemon and daemon.running)
            want = {"start": True, "on": True, "stop": False, "off": False}.get(arg, not running)
            label = "Start background indexing" if want else "Stop background indexing"
            return [Action(label, f"currently {'running' if running else 'stopped'}",
                           f">daemon {'start' if want else 'stop'}",
                           lambda w=want: self._set_daemon(w))]
        current = bool(daemon and (daemon.watcher_enabled if name == "watcher" else daemon.clipboard_enabled))
        words = {"on": True, "start": True, "enable": True, "off": False, "stop": False, "disable": False}
        want = words.get(arg, not current)
        what = "file watcher" if name == "watcher" else "clipboard listener"
        return [Action(f"{'Enable' if want else 'Disable'} {what}", f"currently {'on' if current else 'off'}",
                       f">{name} {'on' if want else 'off'}", lambda w=want, n=name: self._set_service(n, w))]

    # ------------------------------------------------------------------ execution
    def resolve(self, text: str) -> Action | None:
        """The action Enter would run for *text* (first runnable suggestion)."""
        for a in self.suggest(text):
            if a.run is not None:
                return a
        return None

    def run_shell(self, command: str) -> ActionResult:
        shell = os.environ.get("SHELL") or "/bin/sh"
        if not shutil.which(shell):
            shell = "/bin/sh"
        cwd = _home()
        if command.rstrip().endswith("&"):
            cmd = command.rstrip()[:-1].rstrip()
            try:
                subprocess.Popen([shell, "-c", cmd], cwd=cwd, start_new_session=True, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except OSError as exc:
                return ActionResult(False, f"could not start: {exc}")
            return ActionResult(True, f"started: {cmd}")
        started = time.monotonic()
        try:
            proc = subprocess.run([shell, "-c", command], cwd=cwd, capture_output=True,
                                  timeout=self.cfg.shell_timeout_s, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired as exc:
            out = (exc.stdout or b"") + (exc.stderr or b"")
            return ActionResult(False, f"timed out after {self.cfg.shell_timeout_s}s",
                                out.decode(errors="replace")[-MAX_OUTPUT:])
        except OSError as exc:
            return ActionResult(False, f"could not run: {exc}")
        out = proc.stdout.decode(errors="replace")
        err = proc.stderr.decode(errors="replace")
        text = out + (("\n" if out and not out.endswith("\n") else "") + err if err else "")
        elapsed = time.monotonic() - started
        ok = proc.returncode == 0
        return ActionResult(ok, f"exit {proc.returncode} · {elapsed:.2f}s", text[-MAX_OUTPUT:] or "(no output)")

    def _codium(self, path: str) -> ActionResult:
        try:
            open_in_codium(path)
        except LaunchError as exc:
            return ActionResult(False, str(exc))
        return ActionResult(True, f"opened {path} in VSCodium")

    def _open_path(self, path: str) -> ActionResult:
        if not os.path.exists(path):
            return ActionResult(False, f"{path} does not exist")
        try:
            spawn_detached(["xdg-open", path])
        except LaunchError as exc:
            return ActionResult(False, str(exc))
        return ActionResult(True, f"opened {path}")

    def _open_config(self) -> ActionResult:
        if not os.path.exists(self.cfg.path):
            try:
                self.cfg.save()
            except OSError as exc:
                return ActionResult(False, f"cannot create config: {exc}")
        try:
            spawn_detached(editor_argv(self.cfg, self.cfg.path))
        except LaunchError as exc:
            return ActionResult(False, str(exc))
        return ActionResult(True, f"opened {self.cfg.path} (restart Aether to apply changes)")

    def _reindex(self, force: bool) -> ActionResult:
        daemon = self.daemon()
        if daemon is None:
            return ActionResult(False, "indexing unavailable (database failed to open)")
        if not daemon.running:
            daemon.start(initial_scan=False)
        daemon.enqueue_full(force=force)
        return ActionResult(True, "full re-index queued" if force else "re-index queued")

    def _set_daemon(self, want: bool) -> ActionResult:
        daemon = self.daemon()
        if daemon is None:
            return ActionResult(False, "indexing unavailable (database failed to open)")
        daemon.start() if want else daemon.stop()
        return ActionResult(True, "background indexing started" if want else "background indexing stopped")

    def _set_service(self, name: str, want: bool) -> ActionResult:
        daemon = self.daemon()
        if daemon is None:
            return ActionResult(False, "indexing unavailable (database failed to open)")
        if name == "watcher":
            daemon.set_watcher(want)
            state = daemon.status.watcher
        else:
            daemon.set_clipboard(want)
            state = daemon.status.clipboard
        return ActionResult(True, f"{name} {'enabled' if want else 'disabled'} ({state})")
