"""Settings window (General, Appearance, Devices, Content Search, Keyboard Shortcuts, Updates)."""

from __future__ import annotations

import json
import os
import subprocess

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QKeySequence
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QKeySequenceEdit,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QStackedWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from aether import __version__, service, updater
from aether.config import contract, expand
from aether.keybindings import ACTIONS, BY_ID, Keymap, normalize
from aether.ui.icons import icon, installed_themes


def _hint(text: str, name: str = "Hint") -> QLabel:
    lbl = QLabel(text)
    lbl.setObjectName(name)
    lbl.setWordWrap(True)
    return lbl


def _section(text: str) -> QLabel:
    lbl = QLabel(text)
    lbl.setObjectName("SectionTitle")
    return lbl


def to_qt(seq: str) -> QKeySequence:
    """Our canonical spelling -> QKeySequence (Qt spells PgDown 'PgDown' too, Del 'Del')."""
    return QKeySequence(seq)


def from_qt(ks: QKeySequence) -> str:
    return normalize(ks.toString(QKeySequence.SequenceFormat.PortableText).split(",")[0].strip())


class PathList(QWidget):
    """Editable list of folders (watch dirs, bookmarks)."""

    def __init__(self, paths: list[str], parent=None):
        super().__init__(parent)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.list = QListWidget()
        self.list.setMaximumHeight(120)
        for p in paths:
            self.list.addItem(contract(p))
        lay.addWidget(self.list, 1)
        col = QVBoxLayout()
        add = QPushButton("Add…")
        rem = QPushButton("Remove")
        add.clicked.connect(self._add)
        rem.clicked.connect(lambda: [self.list.takeItem(self.list.row(i)) for i in self.list.selectedItems()])
        col.addWidget(add)
        col.addWidget(rem)
        col.addStretch(1)
        lay.addLayout(col)

    def _add(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "Choose Folder", os.path.expanduser("~"))
        if d:
            self.list.addItem(contract(d))

    def paths(self) -> list[str]:
        return [expand(self.list.item(i).text()) for i in range(self.list.count())]


# =============================================================================== keyboard page


class KeybindingEditor(QWidget):
    """Search, edit (primary + alternate), detect conflicts, reset, import/export."""

    changed = pyqtSignal()

    def __init__(self, keymap: Keymap, parent=None):
        super().__init__(parent)
        self.keymap = Keymap(keymap.overrides())   # edit a copy
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        top = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search by action or shortcut (e.g. “trash” or “ctrl+d”)…")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._filter)
        top.addWidget(self.search, 1)
        self.only_changed = QCheckBox("Changed only")
        self.only_changed.toggled.connect(lambda _: self._filter(self.search.text()))
        top.addWidget(self.only_changed)
        lay.addLayout(top)

        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Action", "Shortcut", "Alternate"])
        self.tree.setRootIsDecorated(True)
        self.tree.setUniformRowHeights(True)
        self.tree.setAlternatingRowColors(True)
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.tree.header().resizeSection(1, 150)
        self.tree.header().resizeSection(2, 150)
        self.tree.currentItemChanged.connect(self._select)
        lay.addWidget(self.tree, 1)

        edit = QHBoxLayout()
        edit.addWidget(QLabel("Shortcut:"))
        self.primary = QKeySequenceEdit()
        self.primary.setMaximumSequenceLength(1)
        self.primary.setClearButtonEnabled(True)
        edit.addWidget(self.primary, 1)
        edit.addWidget(QLabel("Alternate:"))
        self.alternate = QKeySequenceEdit()
        self.alternate.setMaximumSequenceLength(1)
        self.alternate.setClearButtonEnabled(True)
        edit.addWidget(self.alternate, 1)
        self.reset_one = QPushButton("Default")
        self.reset_one.setToolTip("Restore this action's default shortcut")
        edit.addWidget(self.reset_one)
        lay.addLayout(edit)
        self.warning = _hint("", "Warning")
        lay.addWidget(self.warning)

        bottom = QHBoxLayout()
        self.reset_all = QPushButton("Reset All…")
        imp = QPushButton("Import…")
        exp = QPushButton("Export…")
        bottom.addWidget(self.reset_all)
        bottom.addStretch(1)
        bottom.addWidget(imp)
        bottom.addWidget(exp)
        lay.addLayout(bottom)
        lay.addWidget(_hint("Click a shortcut field and press the keys. Shortcuts are saved to "
                            "~/.config/aether/config.json under “keybindings”, so you can also edit them there."))

        self.primary.editingFinished.connect(self._commit)
        self.alternate.editingFinished.connect(self._commit)
        self.primary.keySequenceChanged.connect(lambda _: self._commit())
        self.alternate.keySequenceChanged.connect(lambda _: self._commit())
        self.reset_one.clicked.connect(self._reset_current)
        self.reset_all.clicked.connect(self._reset_all)
        imp.clicked.connect(self._import)
        exp.clicked.connect(self._export)
        self._loading = False
        self._items: dict[str, QTreeWidgetItem] = {}
        self._build()

    def _build(self) -> None:
        self.tree.clear()
        self._items.clear()
        cats: dict[str, QTreeWidgetItem] = {}
        for a in ACTIONS:
            cat = cats.get(a.category)
            if cat is None:
                cat = QTreeWidgetItem([a.category])
                f = cat.font(0)
                f.setBold(True)
                cat.setFont(0, f)
                cat.setFlags(Qt.ItemFlag.ItemIsEnabled)
                self.tree.addTopLevelItem(cat)
                cats[a.category] = cat
            it = QTreeWidgetItem([a.label.rstrip("…"), "", ""])
            it.setIcon(0, icon(a.icon))
            it.setData(0, Qt.ItemDataRole.UserRole, a.id)
            it.setToolTip(0, a.id)
            cat.addChild(it)
            self._items[a.id] = it
        self.tree.expandAll()
        self._refresh_rows()

    def _refresh_rows(self) -> None:
        conflicts = self.keymap.conflicts()
        clash = {s for s in conflicts}
        for aid, it in self._items.items():
            seqs = self.keymap.get(aid)
            for col in (1, 2):
                s = seqs[col - 1] if len(seqs) >= col else ""
                it.setText(col, QKeySequence(s).toString(QKeySequence.SequenceFormat.NativeText) if s else "")
                it.setForeground(col, Qt.GlobalColor.red if s in clash else it.foreground(0))
            f = it.font(0)
            f.setItalic(aid in self.keymap.overrides())
            it.setFont(0, f)
        n = len(conflicts)
        self.warning.setText(
            "" if not n else f"{n} shortcut{'s are' if n != 1 else ' is'} assigned to more than one action: " +
            "; ".join(f"{s} → {', '.join(BY_ID[a].label.rstrip('…') for a in ids)}" for s, ids in conflicts.items()))

    def _filter(self, text: str) -> None:
        t = text.lower().strip()
        nt = normalize(text) if "+" in text or len(text) <= 3 else ""
        changed = self.keymap.overrides()
        for i in range(self.tree.topLevelItemCount()):
            cat = self.tree.topLevelItem(i)
            any_visible = False
            for j in range(cat.childCount()):
                it = cat.child(j)
                aid = it.data(0, Qt.ItemDataRole.UserRole)
                seqs = self.keymap.get(aid)
                match = (not t or t in BY_ID[aid].label.lower() or t in aid or (nt and nt in seqs)
                         or any(t in s.lower() for s in seqs))
                if self.only_changed.isChecked() and aid not in changed:
                    match = False
                it.setHidden(not match)
                any_visible |= match
            cat.setHidden(not any_visible)

    def _current_id(self) -> str:
        it = self.tree.currentItem()
        return it.data(0, Qt.ItemDataRole.UserRole) if it else ""

    def _select(self, *_):
        aid = self._current_id()
        self._loading = True
        seqs = self.keymap.get(aid) if aid else []
        self.primary.setKeySequence(to_qt(seqs[0]) if seqs else QKeySequence())
        self.alternate.setKeySequence(to_qt(seqs[1]) if len(seqs) > 1 else QKeySequence())
        for w in (self.primary, self.alternate, self.reset_one):
            w.setEnabled(bool(aid))
        self._loading = False

    def _commit(self) -> None:
        if self._loading:
            return
        aid = self._current_id()
        if not aid:
            return
        seqs = [s for s in (from_qt(self.primary.keySequence()), from_qt(self.alternate.keySequence())) if s]
        seqs = list(dict.fromkeys(seqs))
        if seqs == self.keymap.get(aid):
            return
        for s in seqs:
            others = self.keymap.who_uses(s, exclude=aid)
            if others and s not in self.keymap.get(aid):
                names = ", ".join(BY_ID[o].label.rstrip("…") for o in others)
                ans = QMessageBox.question(
                    self, "Shortcut Already Used",
                    f"{s} is already used by “{names}”.\n\nRemove it from there and use it for "
                    f"“{BY_ID[aid].label.rstrip('…')}”?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
                if ans == QMessageBox.StandardButton.Yes:
                    for o in others:
                        self.keymap.set(o, [x for x in self.keymap.get(o) if x != s])
        self.keymap.set(aid, seqs)
        self._refresh_rows()
        self.changed.emit()

    def _reset_current(self) -> None:
        aid = self._current_id()
        if aid:
            self.keymap.set(aid, list(BY_ID[aid].defaults))
            self._select()
            self._refresh_rows()
            self.changed.emit()

    def _reset_all(self) -> None:
        if QMessageBox.question(self, "Reset Shortcuts", "Restore every shortcut to its default?") == \
                QMessageBox.StandardButton.Yes:
            self.keymap = Keymap({})
            self._select()
            self._refresh_rows()
            self.changed.emit()

    def _import(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Import Shortcuts", os.path.expanduser("~"), "JSON (*.json)")
        if not path:
            return
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            data = data.get("keybindings", data) if isinstance(data, dict) else {}
            km = Keymap(data)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "Import Shortcuts", f"Could not read {path}:\n{exc}")
            return
        self.keymap = km
        self._select()
        self._refresh_rows()
        self.changed.emit()
        if km.warnings:
            QMessageBox.information(self, "Import Shortcuts", "\n".join(km.warnings[:15]))

    def _export(self) -> None:
        path, _ = QFileDialog.getSaveFileName(self, "Export Shortcuts",
                                              os.path.expanduser("~/aether-shortcuts.json"), "JSON (*.json)")
        if not path:
            return
        full = {a.id: self.keymap.get(a.id) for a in ACTIONS}
        try:
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"keybindings": full}, fh, indent=2)
                fh.write("\n")
        except OSError as exc:
            QMessageBox.warning(self, "Export Shortcuts", str(exc))


# =============================================================================== settings dialog


class SettingsDialog(QDialog):
    applied = pyqtSignal()

    PAGES = ("General", "Appearance", "Devices", "Content Search", "Keyboard Shortcuts", "Updates")
    ICONS = ("preferences-system", "preferences-desktop-theme", "drive-harddisk", "edit-find",
             "preferences-desktop-keyboard", "system-software-update")

    def __init__(self, cfg, keymap: Keymap, backend_getter=None, page: str = "General", parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self.backend_getter = backend_getter or (lambda: None)
        self.setWindowTitle("Settings")
        self.resize(860, 600)
        outer = QVBoxLayout(self)
        body = QHBoxLayout()
        outer.addLayout(body, 1)
        self.nav = QListWidget()
        self.nav.setObjectName("Sidebar")
        self.nav.setFixedWidth(200)
        self.stack = QStackedWidget()
        body.addWidget(self.nav)
        body.addWidget(self.stack, 1)
        for name, ic in zip(self.PAGES, self.ICONS):
            self.nav.addItem(QListWidgetItem(icon(ic), name))
        builders = (self._general, self._appearance, self._devices, self._search, None, self._updates)
        for b in builders:
            if b is None:
                self.keys = KeybindingEditor(keymap)
                page_w = QWidget()
                pl = QVBoxLayout(page_w)
                pl.addWidget(_section("Keyboard Shortcuts"))
                pl.addWidget(self.keys, 1)
                self.stack.addWidget(page_w)
            else:
                self.stack.addWidget(b())
        self.nav.currentRowChanged.connect(self.stack.setCurrentIndex)
        self.nav.setCurrentRow(self.PAGES.index(page) if page in self.PAGES else 0)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Apply |
                              QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self._ok)
        bb.rejected.connect(self.reject)
        bb.button(QDialogButtonBox.StandardButton.Apply).clicked.connect(self.apply)
        outer.addWidget(bb)

    # ------------------------------------------------------------------ pages
    def _page(self, title: str) -> tuple[QWidget, QFormLayout]:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.addWidget(_section(title))
        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        lay.addLayout(form)
        lay.addStretch(1)
        return w, form

    def _general(self) -> QWidget:
        w, f = self._page("General")
        c = self.cfg
        self.start_dir = QLineEdit(contract(c.start_dir))
        f.addRow("Start in:", self.start_dir)
        self.restore = QCheckBox("Reopen the tabs and folders from last time")
        self.restore.setChecked(c.restore_session)
        f.addRow("", self.restore)
        self.single_click = QCheckBox("Open files and folders with a single click")
        self.single_click.setChecked(c.single_click)
        f.addRow("", self.single_click)
        self.confirm_trash = QCheckBox("Ask before moving items to the Trash")
        self.confirm_trash.setChecked(c.confirm_trash)
        f.addRow("", self.confirm_trash)
        self.confirm_delete = QCheckBox("Ask before deleting permanently")
        self.confirm_delete.setChecked(c.confirm_delete)
        f.addRow("", self.confirm_delete)
        self.terminal = QLineEdit(c.terminal)
        self.terminal.setPlaceholderText("auto-detect (kitty, foot, alacritty, wezterm, konsole, …)")
        f.addRow("Terminal:", self.terminal)
        self.editor = QLineEdit(c.editor or c.get("editor_cmd", ""))
        self.editor.setPlaceholderText("auto-detect (codium, code, $VISUAL, $EDITOR)")
        f.addRow("Code editor:", self.editor)
        default_btn = QPushButton("Make Aether the Default File Manager")
        default_btn.clicked.connect(self._make_default)
        f.addRow("", default_btn)
        return w

    def _appearance(self) -> QWidget:
        w, f = self._page("Appearance")
        c = self.cfg
        self.theme = QComboBox()
        for label, val in (("Sculk (Glassmorphic)", "sculk"), ("Aether", "aether"),
                           ("Dark", "dark"), ("Light", "light")):
            self.theme.addItem(label, val)
        cur_t = c.theme.get("preset", "sculk") if isinstance(c.theme, dict) else str(c.theme).lower()
        self.theme.setCurrentIndex(max(0, self.theme.findData(cur_t)))
        f.addRow("Theme:", self.theme)
        self.icon_theme = QComboBox()
        self.icon_theme.addItem("Automatic (follow desktop)", "")
        for t in installed_themes():
            self.icon_theme.addItem(t, t)
        i = self.icon_theme.findData(c.icon_theme)
        self.icon_theme.setCurrentIndex(max(0, i))
        f.addRow("Icon theme:", self.icon_theme)
        self.view_mode = QComboBox()
        for label, val in (("Icons", "icons"), ("Compact", "compact"), ("Details", "details")):
            self.view_mode.addItem(label, val)
        self.view_mode.setCurrentIndex(max(0, self.view_mode.findData(c.view_mode)))
        f.addRow("Default view:", self.view_mode)
        self.icon_size = QSpinBox()
        self.icon_size.setRange(16, 256)
        self.icon_size.setSingleStep(16)
        self.icon_size.setValue(c.icon_size)
        f.addRow("Icon size:", self.icon_size)
        self.show_hidden = QCheckBox("Show hidden files")
        self.show_hidden.setChecked(c.show_hidden)
        f.addRow("", self.show_hidden)
        self.thumbs = QCheckBox("Show thumbnails for images, videos and PDFs")
        self.thumbs.setChecked(c.show_thumbnails)
        f.addRow("", self.thumbs)
        self.thumb_max = QDoubleSpinBox()
        self.thumb_max.setRange(1, 2000)
        self.thumb_max.setSuffix(" MB")
        self.thumb_max.setValue(c.thumbnail_max_mb)
        f.addRow("Skip thumbnails above:", self.thumb_max)
        self.menubar = QCheckBox("Show the menu bar (Ctrl+Shift+M)")
        self.menubar.setChecked(c.show_menubar)
        f.addRow("", self.menubar)
        return w

    def _devices(self) -> QWidget:
        w, f = self._page("Devices")
        c = self.cfg
        self.internal = QCheckBox("Show internal partitions (other operating systems, data drives)")
        self.internal.setChecked(c.show_internal_partitions)
        f.addRow("", self.internal)
        self.automount = QCheckBox("Mount USB drives and SD cards automatically when plugged in")
        self.automount.setChecked(c.automount_removable)
        f.addRow("", self.automount)
        self.open_mount = QCheckBox("Open a new tab for drives that were mounted automatically")
        self.open_mount.setChecked(c.open_on_automount)
        f.addRow("", self.open_mount)
        f.addRow(_hint(
            "Mounting uses UDisks, the same service Dolphin and Nautilus use: no root password for USB "
            "drives; internal partitions may ask for your password (polkit). Windows partitions need "
            "<b>ntfs-3g</b> (or the kernel ntfs3 driver), exFAT sticks need <b>exfatprogs</b>. If Windows "
            "was hibernated or used Fast Startup, Aether offers to open the drive read-only so nothing gets "
            "corrupted."))
        return w

    def _search(self) -> QWidget:
        w, f = self._page("Content Search")
        c = self.cfg
        self.cs_enabled = QCheckBox("Enable search inside files (uses Ollama locally — nothing leaves your PC)")
        self.cs_enabled.setChecked(c.content_search_enabled)
        f.addRow("", self.cs_enabled)
        self.watch = PathList(c.watch_dirs)
        f.addRow("Indexed folders:", self.watch)
        self.notes = QLineEdit(contract(c.notes_dir))
        f.addRow("Notes folder:", self.notes)
        self.ollama = QLineEdit(c.ollama_host)
        f.addRow("Ollama address:", self.ollama)
        self.model = QLineEdit(c.embed_model)
        f.addRow("Embedding model:", self.model)
        self.batch = QSpinBox()
        self.batch.setRange(1, 512)
        self.batch.setValue(c.embed_batch_size)
        self.batch.setToolTip("Chunks sent to Ollama per request. Higher is faster on GPUs.")
        f.addRow("Batch size:", self.batch)
        self.watcher = QCheckBox("Re-index files automatically when they change")
        self.watcher.setChecked(c.enable_file_watcher)
        f.addRow("", self.watcher)
        self.clip = QCheckBox("Keep a searchable clipboard history")
        self.clip.setChecked(c.enable_clipboard_watcher)
        f.addRow("", self.clip)
        self.svc = QCheckBox("Keep indexing in the background when Aether is closed")
        self.svc_state = _hint("")
        try:
            self.svc.setChecked(service.service_enabled())
        except Exception:  # noqa: BLE001
            self.svc.setChecked(False)
        self._svc_initial = self.svc.isChecked()
        f.addRow("", self.svc)
        f.addRow("", _hint("Runs a small systemd user service (aether-indexer) that starts when you log in, "
                           "watches the folders above and keeps the index fresh. It runs at low CPU and I/O "
                           "priority. The window talks to it instead of indexing itself."))
        self._update_svc_state()
        f.addRow("", self.svc_state)
        return w

    def _update_svc_state(self) -> None:
        try:
            active = service.service_active()
        except Exception:  # noqa: BLE001
            active = False
        self.svc_state.setText("Background service: running" if active else "Background service: not running")

    def _updates(self) -> QWidget:
        w, f = self._page("Updates")
        self.check_updates = QCheckBox("Check for new versions when Aether starts")
        self.check_updates.setChecked(self.cfg.check_updates)
        f.addRow("", self.check_updates)
        f.addRow("Installed version:", QLabel(__version__))
        f.addRow("Installed as:", QLabel(updater.describe_install()))
        btn = QPushButton("Check Now…")
        btn.clicked.connect(self._check_now)
        f.addRow("", btn)
        if not updater.repo_configured():
            f.addRow("", _hint("This build has no GitHub repository configured, so update checks are off.",
                               "Warning"))
        return w

    # ------------------------------------------------------------------ actions
    def _check_now(self) -> None:
        from aether.ui.dialogs import UpdateDialog
        UpdateDialog(parent=self).exec()

    def _make_default(self) -> None:
        try:
            subprocess.run(["xdg-mime", "default", "aether.desktop", "inode/directory"], check=True, timeout=10,
                           capture_output=True)
            QMessageBox.information(self, "Default File Manager",
                                    "Folders will now open in Aether (from browsers, downloads, other apps).")
        except (OSError, subprocess.SubprocessError) as exc:
            QMessageBox.warning(self, "Default File Manager", f"xdg-mime failed: {exc}")

    def apply(self) -> None:
        v = self.cfg.values
        chosen_theme = self.theme.currentData() or "sculk"
        if isinstance(self.cfg.theme, dict):
            new_theme = dict(self.cfg.theme)
            new_theme["preset"] = chosen_theme
        else:
            new_theme = chosen_theme
        v.update({
            "start_dir": expand(self.start_dir.text().strip() or "~"),
            "restore_session": self.restore.isChecked(),
            "single_click": self.single_click.isChecked(),
            "confirm_trash": self.confirm_trash.isChecked(),
            "confirm_delete": self.confirm_delete.isChecked(),
            "terminal": self.terminal.text().strip(),
            "editor": self.editor.text().strip(),
            "editor_cmd": self.editor.text().strip(),
            "theme": new_theme,
            "icon_theme": self.icon_theme.currentData() or "",
            "view_mode": self.view_mode.currentData(),
            "icon_size": self.icon_size.value(),
            "show_hidden": self.show_hidden.isChecked(),
            "show_thumbnails": self.thumbs.isChecked(),
            "thumbnail_max_mb": float(self.thumb_max.value()),
            "show_menubar": self.menubar.isChecked(),
            "show_internal_partitions": self.internal.isChecked(),
            "automount_removable": self.automount.isChecked(),
            "open_on_automount": self.open_mount.isChecked(),
            "content_search_enabled": self.cs_enabled.isChecked(),
            "watch_dirs": self.watch.paths(),
            "notes_dir": expand(self.notes.text().strip() or "~/Notes"),
            "ollama_host": self.ollama.text().strip() or "http://localhost:11434",
            "embed_model": self.model.text().strip() or "nomic-embed-text",
            "embed_batch_size": self.batch.value(),
            "enable_file_watcher": self.watcher.isChecked(),
            "enable_clipboard_watcher": self.clip.isChecked(),
            "check_updates": self.check_updates.isChecked(),
            "keybindings": self.keys.keymap.overrides(),
        })
        try:
            self.cfg.save()
        except OSError as exc:
            QMessageBox.warning(self, "Settings", f"Could not save settings: {exc}")
        if self.svc.isChecked() != self._svc_initial:
            try:
                if self.svc.isChecked():
                    service.install_service()
                else:
                    service.uninstall_service()
                self._svc_initial = self.svc.isChecked()
            except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                QMessageBox.warning(self, "Background Service", f"Could not change the service:\n{exc}")
            self._update_svc_state()
        self.applied.emit()

    def _ok(self) -> None:
        self.apply()
        self.accept()
