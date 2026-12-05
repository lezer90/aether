"""Keyboard shortcut registry.

Every command in Aether has a stable id (e.g. ``edit.copy``). Users override shortcuts
in ``config.json`` under ``"keybindings"``::

    "keybindings": {
        "view.toggle_hidden": ["Ctrl+H", "Alt+."],
        "go.home": "Alt+Home",
        "pane.split": []                # [] unbinds
    }

Shortcut strings use Qt's portable text format ("Ctrl+Shift+N", "F2", "Alt+Left").
This module has no Qt dependency so it can be validated and tested headless.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ActionDef:
    id: str
    label: str
    category: str
    defaults: tuple[str, ...] = ()
    icon: str = ""


A = ActionDef
ACTIONS: list[ActionDef] = [
    # File
    A("file.new_window", "New Window", "File", ("Ctrl+N",), "window-new"),
    A("file.new_tab", "New Tab", "File", ("Ctrl+T",), "tab-new"),
    A("file.close_tab", "Close Tab", "File", ("Ctrl+W",), "tab-close"),
    A("file.new_folder", "New Folder…", "File", ("Ctrl+Shift+N", "F10"), "folder-new"),
    A("file.new_file", "New File…", "File", ("Ctrl+Alt+N",), "document-new"),
    A("file.open", "Open", "File", (), "document-open"),
    A("file.open_with", "Open With…", "File", (), "system-run"),
    A("file.open_new_tab", "Open in New Tab", "File", ("Ctrl+Return",), "tab-new"),
    A("file.terminal", "Open Terminal Here", "File", ("F4", "Ctrl+Alt+T"), "utilities-terminal"),
    A("file.rename", "Rename…", "File", ("F2",), "edit-rename"),
    A("file.trash", "Move to Trash", "File", ("Del",), "user-trash"),
    A("file.delete", "Delete Permanently", "File", ("Shift+Del",), "edit-delete"),
    A("file.duplicate", "Duplicate", "File", ("Ctrl+D",), "edit-copy"),
    A("file.symlink", "Create Link", "File", (), "insert-link"),
    A("file.compress", "Compress…", "File", (), "archive-insert"),
    A("file.extract_here", "Extract Here", "File", (), "archive-extract"),
    A("file.extract_to", "Extract To…", "File", (), "archive-extract"),
    A("file.detonate", "Open in Isolated Sandbox", "File", (), "security-high"),
    A("file.properties", "Properties", "File", ("Alt+Return",), "document-properties"),
    A("file.quit", "Quit", "File", ("Ctrl+Q",), "application-exit"),
    # Edit
    A("edit.undo", "Undo", "Edit", ("Ctrl+Z",), "edit-undo"),
    A("edit.cut", "Cut", "Edit", ("Ctrl+X",), "edit-cut"),
    A("edit.copy", "Copy", "Edit", ("Ctrl+C",), "edit-copy"),
    A("edit.paste", "Paste", "Edit", ("Ctrl+V",), "edit-paste"),
    A("edit.copy_path", "Copy Location", "Edit", ("Ctrl+Alt+C",), "edit-copy-path"),
    A("edit.select_all", "Select All", "Edit", ("Ctrl+A",), "edit-select-all"),
    A("edit.invert_selection", "Invert Selection", "Edit", ("Ctrl+Shift+A",), "edit-select-invert"),
    A("edit.filter", "Filter…", "Edit", ("Ctrl+I",), "view-filter"),
    A("edit.find", "Find Files…", "Edit", ("Ctrl+F",), "edit-find"),
    A("edit.content_search", "Search File Contents…", "Edit", ("Ctrl+Shift+F",), "edit-find-replace"),
    A("edit.copy_to_other", "Copy to Other Pane", "Edit", ("Shift+F5",), "edit-copy"),
    A("edit.move_to_other", "Move to Other Pane", "Edit", ("Shift+F6",), "go-next"),
    # View
    A("view.icons", "Icons", "View", ("Ctrl+1",), "view-list-icons"),
    A("view.compact", "Compact", "View", ("Ctrl+2",), "view-list-text"),
    A("view.details", "Details", "View", ("Ctrl+3",), "view-list-details"),
    A("view.canvas", "Spatial Canvas", "View", ("Ctrl+M",), "draw-freehand"),
    A("view.zoom_in", "Zoom In", "View", ("Ctrl++", "Ctrl+="), "zoom-in"),
    A("view.zoom_out", "Zoom Out", "View", ("Ctrl+-",), "zoom-out"),
    A("view.zoom_reset", "Reset Zoom", "View", ("Ctrl+0",), "zoom-original"),
    A("view.toggle_hidden", "Show Hidden Files", "View", ("Ctrl+H", "Alt+."), "view-hidden"),
    A("view.split", "Split View", "View", ("F3",), "view-split-left-right"),
    A("view.sidebar", "Show Sidebar", "View", ("F9",), "view-left-panel"),
    A("view.info_panel", "Show Information Panel", "View", ("F11",), "view-right-panel"),
    A("view.terminal", "Slide-Up Terminal", "View", ("Ctrl+`",), "utilities-terminal"),
    A("view.timeline", "Time-Travel Timeline", "View", ("Alt+T",), "document-open-recent"),
    A("view.menubar", "Show Menubar", "View", ("Ctrl+Shift+M",), "show-menu"),
    A("view.refresh", "Reload", "View", ("F5", "Ctrl+R"), "view-refresh"),
    A("view.location", "Edit Location", "View", ("Ctrl+L", "F6"), "edit-entry"),
    # Go
    A("go.back", "Back", "Go", ("Alt+Left", "Back"), "go-previous"),
    A("go.forward", "Forward", "Go", ("Alt+Right", "Forward"), "go-next"),
    A("go.up", "Up", "Go", ("Alt+Up", "Backspace"), "go-up"),
    A("go.home", "Home", "Go", ("Alt+Home",), "go-home"),
    A("go.trash", "Trash", "Go", (), "user-trash"),
    A("go.root", "Root Folder", "Go", (), "folder-root"),
    A("go.next_tab", "Next Tab", "Go", ("Ctrl+Tab", "Ctrl+PgDown"), "go-next"),
    A("go.prev_tab", "Previous Tab", "Go", ("Ctrl+Shift+Tab", "Ctrl+PgUp"), "go-previous"),
    A("go.other_pane", "Switch Pane", "Go", ("Tab",), "view-split-left-right"),
    A("go.bookmark_add", "Add to Places", "Go", ("Ctrl+B",), "bookmark-new"),
    # Tools
    A("tools.palette", "Command Palette…", "Tools", ("Ctrl+P", "Ctrl+Shift+P"), "system-search"),
    A("tools.clipboard", "Clipboard History", "Tools", ("Ctrl+Shift+V",), "edit-paste"),
    A("tools.reindex", "Re-index Content Search", "Tools", (), "view-refresh"),
    A("tools.rice", "Rice Studio…", "Tools", ("Ctrl+Shift+R",), "preferences-desktop-theme"),
    A("tools.settings", "Settings…", "Tools", ("Ctrl+,",), "configure"),
    A("tools.keybindings", "Keyboard Shortcuts…", "Tools", ("Ctrl+Alt+,",), "configure-shortcuts"),
    A("help.updates", "Check for Updates…", "Help", (), "system-software-update"),
    A("help.about", "About Aether", "Help", (), "help-about"),
]
BY_ID = {a.id: a for a in ACTIONS}

# Keys that only make sense while a file view has focus (so text fields keep them).
VIEW_SCOPED = {"go.up", "file.trash", "file.delete", "go.other_pane", "edit.select_all", "edit.cut", "edit.copy",
               "edit.paste", "file.rename", "file.open_new_tab"}


def normalize(seq: str) -> str:
    """Canonical spelling so 'ctrl+shift+n' and 'Shift+Ctrl+N' compare equal."""
    seq = seq.strip()
    if not seq:
        return ""
    if seq.endswith("++"):
        parts = seq[:-2].split("+") + ["+"]
    else:
        parts = seq.split("+")
    mods_order = ["Ctrl", "Alt", "Shift", "Meta"]
    aliases = {"control": "Ctrl", "ctrl": "Ctrl", "alt": "Alt", "shift": "Shift", "meta": "Meta", "super": "Meta",
               "win": "Meta"}
    mods, key = [], ""
    for p in parts:
        lp = p.strip().lower()
        if lp in aliases:
            mods.append(aliases[lp])
        elif p.strip():
            key = p.strip()
    keymap = {"del": "Del", "delete": "Del", "esc": "Esc", "escape": "Esc", "enter": "Return", "return": "Return",
              "pgup": "PgUp", "pageup": "PgUp", "pgdown": "PgDown", "pagedown": "PgDown", "backspace": "Backspace",
              "space": "Space", "tab": "Tab", "home": "Home", "end": "End", "left": "Left", "right": "Right",
              "up": "Up", "down": "Down", "ins": "Ins", "insert": "Ins"}
    k = keymap.get(key.lower(), key.upper() if len(key) == 1 else key[:1].upper() + key[1:])
    ordered = [m for m in mods_order if m in mods]
    return "+".join([*ordered, k])


class Keymap:
    def __init__(self, overrides: dict | None = None):
        self.warnings: list[str] = []
        self.bindings: dict[str, list[str]] = {a.id: [normalize(s) for s in a.defaults] for a in ACTIONS}
        for action_id, value in (overrides or {}).items():
            if action_id not in BY_ID:
                self.warnings.append(f"keybindings: unknown action '{action_id}'")
                continue
            seqs = [value] if isinstance(value, str) else value
            if not isinstance(seqs, list) or not all(isinstance(s, str) for s in seqs):
                self.warnings.append(f"keybindings: '{action_id}' must be a string or a list of strings")
                continue
            self.bindings[action_id] = [n for n in (normalize(s) for s in seqs) if n]
        for seq, ids in self.conflicts().items():
            self.warnings.append(f"keybindings: {seq} is used by {', '.join(ids)}")

    def get(self, action_id: str) -> list[str]:
        return self.bindings.get(action_id, [])

    def set(self, action_id: str, seqs: list[str]) -> None:
        self.bindings[action_id] = [n for n in (normalize(s) for s in seqs) if n]

    def conflicts(self) -> dict[str, list[str]]:
        seen: dict[str, list[str]] = {}
        for action_id, seqs in self.bindings.items():
            for s in seqs:
                seen.setdefault(s, []).append(action_id)
        return {s: ids for s, ids in seen.items() if len(ids) > 1}

    def who_uses(self, seq: str, exclude: str = "") -> list[str]:
        n = normalize(seq)
        return [a for a, seqs in self.bindings.items() if n in seqs and a != exclude]

    def overrides(self) -> dict[str, list[str]]:
        """Only what differs from the defaults (what gets written to config.json)."""
        out = {}
        for a in ACTIONS:
            default = [normalize(s) for s in a.defaults]
            if self.bindings.get(a.id, []) != default:
                out[a.id] = list(self.bindings.get(a.id, []))
        return out
