"""Dialogs: name prompt, conflicts, properties, batch rename, open with, unlock, compress, about, updates."""

from __future__ import annotations

import datetime as _dt
import grp
import os
import pwd
import stat
import threading

from PyQt6.QtCore import QMimeDatabase, QSize, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QFont
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QTabWidget,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from aether import APP_NAME, HOMEPAGE, __version__, fileops, updater
from aether.apps import AppRegistry, DesktopApp
from aether.ui.icons import app_icon, icon
from aether.ui.pane import human_size

MIME = QMimeDatabase()


def mime_of(path: str):
    return MIME.mimeTypeForFile(path)


def _fmt_time(ts: float) -> str:
    return _dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def _title(text: str) -> QLabel:
    lbl = QLabel(text)
    lbl.setObjectName("InfoTitle")
    lbl.setWordWrap(True)
    lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    return lbl


def _hint(text: str, name: str = "Hint") -> QLabel:
    lbl = QLabel(text)
    lbl.setObjectName(name)
    lbl.setWordWrap(True)
    return lbl


# =============================================================================== name prompt


class NameDialog(QDialog):
    """Ask for a file/folder name with live validation."""

    def __init__(self, title: str, label: str, directory: str, initial: str = "", select_stem: bool = True,
                 allow_existing: str = "", parent=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.directory = directory
        self.allow_existing = allow_existing
        lay = QVBoxLayout(self)
        lay.addWidget(QLabel(label))
        self.edit = QLineEdit(initial)
        lay.addWidget(self.edit)
        self.msg = _hint("", "Warning")
        lay.addWidget(self.msg)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        lay.addWidget(self.buttons)
        self.edit.textChanged.connect(self._validate)
        self.setMinimumWidth(420)
        self._validate(initial)
        if initial and select_stem:
            stem = initial.rsplit(".", 1)[0] if "." in initial[1:] else initial
            self.edit.setSelection(0, len(stem))
        else:
            self.edit.selectAll()

    def _validate(self, text: str) -> None:
        text = text.strip()
        problem = ""
        if not text:
            problem = " "
        elif text in (".", ".."):
            problem = "That name is reserved."
        elif "/" in text and not self.windowTitle().startswith("New Folder"):
            problem = "Names cannot contain “/”."
        elif len(text.encode()) > 255:
            problem = "That name is too long."
        elif text != self.allow_existing and os.path.lexists(os.path.join(self.directory, text)):
            problem = "An item with this name already exists."
        elif text.startswith("."):
            self.msg.setObjectName("Hint")
            self.msg.setText("Names starting with a dot are hidden.")
            self.buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(True)
            return
        self.msg.setObjectName("Warning")
        self.msg.setStyleSheet("")
        self.msg.setText(problem.strip())
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(not problem)

    def value(self) -> str:
        return self.edit.text().strip()


# =============================================================================== conflicts


class ConflictDialog(QDialog):
    def __init__(self, req: fileops.ConflictRequest, parent=None):
        super().__init__(parent)
        self.req = req
        self.setWindowTitle("File Already Exists" if not req.dest_is_dir else "Folder Already Exists")
        lay = QVBoxLayout(self)
        name = os.path.basename(req.destination)
        where = os.path.dirname(req.destination)
        if req.source_is_dir and req.dest_is_dir:
            head = f"A folder named “{name}” already exists in “{where}”."
            sub = ("Merging puts the contents of both folders together. "
                   "You will be asked about each file that exists in both.")
        else:
            head = f"“{name}” already exists in “{where}”."
            sub = "Replacing it moves the existing item to the Trash, so you can get it back."
        lay.addWidget(_title(head))
        lay.addWidget(_hint(sub))
        grid = QGridLayout()
        grid.setHorizontalSpacing(16)
        for row, (label, path) in enumerate((("Existing", req.destination), ("New", req.source))):
            try:
                st = os.lstat(path)
                kind = "Folder" if stat.S_ISDIR(st.st_mode) else human_size(st.st_size)
                info = f"{kind} · modified {_fmt_time(st.st_mtime)}"
            except OSError:
                info = "unavailable"
            grid.addWidget(QLabel(f"<b>{label}</b>"), row, 0)
            ic = QLabel()
            ic.setPixmap(icon(mime_of(path).iconName()).pixmap(24, 24) if not os.path.isdir(path)
                         else icon("folder").pixmap(24, 24))
            grid.addWidget(ic, row, 1)
            grid.addWidget(QLabel(info), row, 2)
        lay.addLayout(grid)
        rename_row = QHBoxLayout()
        rename_row.addWidget(QLabel("New name:"))
        self.name_edit = QLineEdit(fileops.unique_name(where, name))
        rename_row.addWidget(self.name_edit)
        lay.addLayout(rename_row)
        self.all = QCheckBox("Do this for all remaining conflicts")
        lay.addWidget(self.all)
        bb = QDialogButtonBox()
        self.btn_cancel = bb.addButton("Cancel", QDialogButtonBox.ButtonRole.RejectRole)
        self.btn_skip = bb.addButton("Skip", QDialogButtonBox.ButtonRole.ActionRole)
        self.btn_rename = bb.addButton("Keep Both", QDialogButtonBox.ButtonRole.ActionRole)
        if req.source_is_dir and req.dest_is_dir:
            self.btn_main = bb.addButton("Merge", QDialogButtonBox.ButtonRole.AcceptRole)
            self._main = "merge"
        else:
            self.btn_main = bb.addButton("Replace", QDialogButtonBox.ButtonRole.AcceptRole)
            self._main = "overwrite"
        self.btn_main.setDefault(True)
        for btn, ans in ((self.btn_cancel, "cancel"), (self.btn_skip, "skip"), (self.btn_rename, "rename"),
                         (self.btn_main, self._main)):
            btn.clicked.connect(lambda _=False, a=ans: self._answer(a))
        lay.addWidget(bb)
        self.setMinimumWidth(520)

    def _answer(self, ans: str) -> None:
        self.req.answer = ans
        self.req.apply_to_all = self.all.isChecked()
        if ans == "rename" and not self.all.isChecked():
            self.req.new_name = self.name_edit.text().strip()
        self.req.event.set()
        self.done(0)

    def reject(self) -> None:
        if not self.req.event.is_set():
            self._answer("cancel")
        else:
            super().reject()


# =============================================================================== properties


class PropertiesDialog(QDialog):
    _size_ready = pyqtSignal(int, int, int)

    def __init__(self, paths: list[str], parent=None):
        super().__init__(parent)
        self.paths = paths
        self.cancel = threading.Event()
        single = len(paths) == 1
        path = paths[0]
        self.setWindowTitle(f"Properties — {os.path.basename(path) or path}" if single else
                            f"Properties — {len(paths)} items")
        lay = QVBoxLayout(self)
        tabs = QTabWidget()
        lay.addWidget(tabs)

        # ---- general
        gen = QWidget()
        form = QFormLayout(gen)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        head = QHBoxLayout()
        ic = QLabel()
        isdir = os.path.isdir(path)
        ic.setPixmap((icon("folder") if isdir and single else icon(mime_of(path).iconName())
                      if single else icon("edit-copy")).pixmap(48, 48))
        head.addWidget(ic)
        head.addWidget(_title(os.path.basename(path) or path if single else f"{len(paths)} items"), 1)
        form.addRow(head)
        if single:
            m = mime_of(path)
            form.addRow("Type:", QLabel(f"{m.comment()} ({m.name()})" if not isdir else "Folder"))
            loc = QLabel(os.path.dirname(path))
            loc.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            loc.setWordWrap(True)
            form.addRow("Location:", loc)
            if os.path.islink(path):
                try:
                    form.addRow("Points to:", QLabel(os.readlink(path)))
                except OSError:
                    pass
        self.size_label = QLabel("Calculating…")
        form.addRow("Size:", self.size_label)
        self.contents_label = QLabel("")
        form.addRow("Contains:", self.contents_label)
        if single:
            try:
                st = os.lstat(path)
                form.addRow("Modified:", QLabel(_fmt_time(st.st_mtime)))
                form.addRow("Accessed:", QLabel(_fmt_time(st.st_atime)))
                birth = getattr(st, "st_birthtime", None)
                if birth:
                    form.addRow("Created:", QLabel(_fmt_time(birth)))
            except OSError:
                pass
        try:
            import shutil
            du = shutil.disk_usage(path if isdir else os.path.dirname(path))
            form.addRow("Free space:", QLabel(f"{human_size(du.free)} of {human_size(du.total)}"))
        except OSError:
            pass
        tabs.addTab(gen, "General")

        # ---- permissions
        perm = QWidget()
        pl = QVBoxLayout(perm)
        try:
            st = os.stat(path)
            mode = st.st_mode
            owner = pwd.getpwuid(st.st_uid).pw_name if _safe(pwd.getpwuid, st.st_uid) else str(st.st_uid)
            group = grp.getgrgid(st.st_gid).gr_name if _safe(grp.getgrgid, st.st_gid) else str(st.st_gid)
        except OSError:
            mode, owner, group = 0, "?", "?"
        self.mode = stat.S_IMODE(mode)
        f2 = QFormLayout()
        f2.addRow("Owner:", QLabel(owner))
        f2.addRow("Group:", QLabel(group))
        pl.addLayout(f2)
        grid = QGridLayout()
        grid.addWidget(QLabel(""), 0, 0)
        for c, t in enumerate(("Read", "Write", "Execute"), 1):
            grid.addWidget(QLabel(f"<b>{t}</b>"), 0, c, Qt.AlignmentFlag.AlignCenter)
        self.checks: dict[int, QCheckBox] = {}
        bits = ((stat.S_IRUSR, stat.S_IWUSR, stat.S_IXUSR), (stat.S_IRGRP, stat.S_IWGRP, stat.S_IXGRP),
                (stat.S_IROTH, stat.S_IWOTH, stat.S_IXOTH))
        for r, (who, row_bits) in enumerate(zip(("Owner", "Group", "Others"), bits), 1):
            grid.addWidget(QLabel(who), r, 0)
            for c, bit in enumerate(row_bits, 1):
                cb = QCheckBox()
                cb.setChecked(bool(self.mode & bit))
                self.checks[bit] = cb
                grid.addWidget(cb, r, c, Qt.AlignmentFlag.AlignCenter)
        pl.addLayout(grid)
        self.octal = QLabel()
        self.octal.setObjectName("Hint")
        pl.addWidget(self.octal)
        for cb in self.checks.values():
            cb.toggled.connect(self._update_octal)
        self._update_octal()
        self.recursive = QCheckBox("Apply to everything inside (folders keep their execute bit)")
        self.recursive.setVisible(any(os.path.isdir(p) for p in paths))
        pl.addWidget(self.recursive)
        writable = all(_owned(p) for p in paths)
        if not writable:
            pl.addWidget(_hint("Only the owner can change permissions.", "Warning"))
            for cb in self.checks.values():
                cb.setEnabled(False)
        pl.addStretch(1)
        tabs.addTab(perm, "Permissions")

        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self._apply)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        self.setMinimumWidth(460)
        self._size_ready.connect(self._show_size)
        threading.Thread(target=self._compute, daemon=True).start()

    def _update_octal(self) -> None:
        m = 0
        for bit, cb in self.checks.items():
            if cb.isChecked():
                m |= bit
        self.octal.setText(f"Mode {m:04o}  ({stat.filemode(m | stat.S_IFREG)[1:]})")

    def _compute(self) -> None:
        total = files = dirs = 0
        for p in self.paths:
            if self.cancel.is_set():
                return
            try:
                if os.path.isdir(p) and not os.path.islink(p):
                    s, f, d = fileops.tree_stats(p, self.cancel)
                    total, files, dirs = total + s, files + f, dirs + d
                else:
                    total += os.lstat(p).st_size
                    files += 1
            except OSError:
                pass
        if not self.cancel.is_set():
            self._size_ready.emit(total, files, dirs)

    def _show_size(self, total: int, files: int, dirs: int) -> None:
        self.size_label.setText(f"{human_size(total)} ({total:,} bytes)")
        bits = []
        if files:
            bits.append(f"{files:,} file{'s' if files != 1 else ''}")
        if dirs:
            bits.append(f"{dirs:,} folder{'s' if dirs != 1 else ''}")
        self.contents_label.setText(", ".join(bits) or "Nothing")

    def _apply(self) -> None:
        new = 0
        for bit, cb in self.checks.items():
            if cb.isChecked():
                new |= bit
        if new != self.mode or self.recursive.isChecked():
            mask = 0o777
            errors = fileops.chmod_tree(self.paths, new, mask & ~new, self.recursive.isChecked())
            if errors:
                QMessageBox.warning(self, "Permissions", "\n".join(errors[:10]))
        self.accept()

    def done(self, r: int) -> None:
        self.cancel.set()
        super().done(r)


def _safe(fn, arg) -> bool:
    try:
        fn(arg)
        return True
    except KeyError:
        return False


def _owned(path: str) -> bool:
    try:
        return os.lstat(path).st_uid == os.getuid() or os.getuid() == 0
    except OSError:
        return False


# =============================================================================== batch rename


class BatchRenameDialog(QDialog):
    """Rename many files at once: find/replace (optionally regex), numbering, case."""

    def __init__(self, directory: str, names: list[str], parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"Rename {len(names)} Items")
        self.directory = directory
        self.names = names
        self.pairs: list[tuple[str, str]] = []
        lay = QVBoxLayout(self)
        form = QFormLayout()
        self.mode = QComboBox()
        self.mode.addItems(["Find and replace", "Rename with numbers", "Change case"])
        form.addRow("Method:", self.mode)
        self.find = QLineEdit()
        self.replace = QLineEdit()
        self.regex = QCheckBox("Regular expression")
        form.addRow("Find:", self.find)
        form.addRow("Replace with:", self.replace)
        form.addRow("", self.regex)
        self.pattern = QLineEdit("Photo ###")
        self.pattern.setToolTip("# is replaced with the number (### → 001). The extension is kept.")
        self.start = QSpinBox()
        self.start.setRange(0, 999999)
        self.start.setValue(1)
        form.addRow("Pattern:", self.pattern)
        form.addRow("Start at:", self.start)
        self.case = QComboBox()
        self.case.addItems(["lowercase", "UPPERCASE", "Title Case", "snake_case", "kebab-case"])
        form.addRow("Case:", self.case)
        self.keep_ext = QCheckBox("Keep file extensions")
        self.keep_ext.setChecked(True)
        form.addRow("", self.keep_ext)
        lay.addLayout(form)
        self.preview = QListWidget()
        self.preview.setAlternatingRowColors(True)
        lay.addWidget(self.preview, 1)
        self.msg = _hint("", "Warning")
        lay.addWidget(self.msg)
        self.bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        self.bb.button(QDialogButtonBox.StandardButton.Ok).setText("Rename")
        self.bb.accepted.connect(self.accept)
        self.bb.rejected.connect(self.reject)
        lay.addWidget(self.bb)
        self.rows = {"find": (self.find, self.replace, self.regex), "num": (self.pattern, self.start),
                     "case": (self.case,)}
        for w in (self.find, self.replace, self.pattern):
            w.textChanged.connect(self._update)
        self.regex.toggled.connect(self._update)
        self.keep_ext.toggled.connect(self._update)
        self.start.valueChanged.connect(self._update)
        self.case.currentIndexChanged.connect(self._update)
        self.mode.currentIndexChanged.connect(self._mode_changed)
        self._form = form
        self._mode_changed()
        self.resize(620, 520)

    def _mode_changed(self) -> None:
        m = self.mode.currentIndex()
        for key, widgets in self.rows.items():
            show = (key == "find" and m == 0) or (key == "num" and m == 1) or (key == "case" and m == 2)
            for w in widgets:
                w.setVisible(show)
                lbl = self._form.labelForField(w)
                if lbl:
                    lbl.setVisible(show)
        self._update()

    def _split(self, name: str) -> tuple[str, str]:
        if not self.keep_ext.isChecked() or os.path.isdir(os.path.join(self.directory, name)):
            return name, ""
        if name.lower().endswith((".tar.gz", ".tar.xz", ".tar.bz2", ".tar.zst")):
            i = name.lower().rfind(".tar.")
            return name[:i], name[i:]
        if "." in name[1:]:
            stem, ext = name.rsplit(".", 1)
            return stem, "." + ext
        return name, ""

    def new_names(self) -> list[str]:
        import re
        out = []
        m = self.mode.currentIndex()
        for i, name in enumerate(self.names):
            stem, ext = self._split(name)
            if m == 0:
                find = self.find.text()
                if not find:
                    new = stem
                elif self.regex.isChecked():
                    try:
                        new = re.sub(find, self.replace.text(), stem)
                    except re.error as exc:
                        raise ValueError(f"Invalid expression: {exc}") from exc
                else:
                    new = stem.replace(find, self.replace.text())
            elif m == 1:
                pat = self.pattern.text() or "#"
                num = self.start.value() + i
                hashes = re.search(r"#+", pat)
                if hashes:
                    new = pat[:hashes.start()] + str(num).zfill(len(hashes.group())) + pat[hashes.end():]
                else:
                    new = f"{pat}{num}"
            else:
                c = self.case.currentIndex()
                words = re.split(r"[\s_\-]+", stem.strip())
                new = [stem.lower(), stem.upper(), " ".join(w[:1].upper() + w[1:].lower() for w in words),
                       "_".join(w.lower() for w in words if w), "-".join(w.lower() for w in words if w)][c]
            out.append(new + ext)
        return out

    def _update(self) -> None:
        self.preview.clear()
        ok = self.bb.button(QDialogButtonBox.StandardButton.Ok)
        try:
            new = self.new_names()
        except ValueError as exc:
            self.msg.setText(str(exc))
            ok.setEnabled(False)
            return
        changed = 0
        for old, n in zip(self.names, new):
            it = QListWidgetItem(f"{old}   →   {n}" if old != n else old)
            if old != n:
                changed += 1
                f = it.font()
                f.setBold(True)
                it.setFont(f)
            self.preview.addItem(it)
        self.pairs, problem = fileops.plan_batch_rename(self.directory, self.names, new)
        self.msg.setText(problem or ("" if changed else "Nothing would change."))
        ok.setEnabled(not problem and bool(self.pairs))


# =============================================================================== open with


class OpenWithDialog(QDialog):
    def __init__(self, registry: AppRegistry, paths: list[str], parent=None):
        super().__init__(parent)
        self.registry = registry
        self.paths = paths
        self.mime = mime_of(paths[0])
        self.setWindowTitle("Open With")
        lay = QVBoxLayout(self)
        lay.addWidget(_hint(f"Choose an application to open “{os.path.basename(paths[0])}”"
                            + (f" and {len(paths) - 1} more" if len(paths) > 1 else "")
                            + f"  ({self.mime.comment()})"))
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search applications…")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._fill)
        lay.addWidget(self.search)
        self.list = QListWidget()
        self.list.setIconSize(QSize(24, 24))
        self.list.itemDoubleClicked.connect(lambda *_: self.accept())
        lay.addWidget(self.list, 1)
        crow = QHBoxLayout()
        crow.addWidget(QLabel("Or a command:"))
        self.command = QLineEdit()
        self.command.setPlaceholderText("e.g. gimp, or mpv --loop %f")
        crow.addWidget(self.command, 1)
        lay.addLayout(crow)
        self.remember = QCheckBox(f"Always use this application for {self.mime.comment()} files")
        lay.addWidget(self.remember)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Open | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        mimes = [self.mime.name(), *self.mime.allAncestors()]
        self.recommended = registry.for_mime(mimes)
        self._fill("")
        self.resize(480, 560)

    def _fill(self, text: str) -> None:
        self.list.clear()
        text = text.lower().strip()
        rec_ids = {a.id for a in self.recommended}
        groups = (("Recommended", self.recommended),
                  ("All Applications", [a for a in self.registry.visible() if a.id not in rec_ids]))
        for title, apps in groups:
            apps = [a for a in apps if not text or text in a.name.lower() or text in a.generic_name.lower()]
            if not apps:
                continue
            head = QListWidgetItem(title)
            head.setFlags(Qt.ItemFlag.NoItemFlags)
            f = head.font()
            f.setBold(True)
            head.setFont(f)
            self.list.addItem(head)
            for a in apps:
                it = QListWidgetItem(icon(a.icon) if a.icon and not os.path.isabs(a.icon) else
                                     (_file_icon(a.icon) if a.icon else icon("application-x-executable")),
                                     a.name + (f"  —  {a.generic_name}" if a.generic_name else ""))
                it.setData(Qt.ItemDataRole.UserRole, a)
                self.list.addItem(it)
                if self.list.currentItem() is None:
                    self.list.setCurrentItem(it)

    def chosen(self) -> tuple[DesktopApp | None, str]:
        cmd = self.command.text().strip()
        if cmd:
            return None, cmd
        it = self.list.currentItem()
        return (it.data(Qt.ItemDataRole.UserRole) if it else None), ""


def _file_icon(path: str):
    from PyQt6.QtGui import QIcon
    return QIcon(path) if os.path.exists(path) else icon("application-x-executable")


# =============================================================================== unlock


class PassphraseDialog(QDialog):
    def __init__(self, device_name: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Unlock Encrypted Drive")
        lay = QVBoxLayout(self)
        head = QHBoxLayout()
        ic = QLabel()
        ic.setPixmap(icon("dialog-password").pixmap(40, 40) if not icon("dialog-password").isNull()
                     else icon("drive-harddisk").pixmap(40, 40))
        head.addWidget(ic)
        head.addWidget(_title(f"“{device_name}” is encrypted"), 1)
        lay.addLayout(head)
        lay.addWidget(_hint("Enter the passphrase to unlock it. It is passed to UDisks and never stored."))
        self.edit = QLineEdit()
        self.edit.setEchoMode(QLineEdit.EchoMode.Password)
        lay.addWidget(self.edit)
        self.show_pw = QCheckBox("Show passphrase")
        self.show_pw.toggled.connect(lambda on: self.edit.setEchoMode(
            QLineEdit.EchoMode.Normal if on else QLineEdit.EchoMode.Password))
        lay.addWidget(self.show_pw)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.button(QDialogButtonBox.StandardButton.Ok).setText("Unlock")
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        self.setMinimumWidth(420)

    def value(self) -> str:
        return self.edit.text()


# =============================================================================== compress


class CompressDialog(QDialog):
    def __init__(self, directory: str, default_stem: str, formats: dict[str, str], parent=None):
        super().__init__(parent)
        self.setWindowTitle("Compress")
        self.directory = directory
        lay = QVBoxLayout(self)
        form = QFormLayout()
        self.name = QLineEdit(default_stem)
        form.addRow("Archive name:", self.name)
        self.fmt = QComboBox()
        for label, ext in formats.items():
            self.fmt.addItem(label, ext)
        form.addRow("Format:", self.fmt)
        loc_row = QHBoxLayout()
        self.loc = QLineEdit(directory)
        browse = QPushButton("Browse…")
        browse.clicked.connect(self._browse)
        loc_row.addWidget(self.loc, 1)
        loc_row.addWidget(browse)
        form.addRow("Location:", loc_row)
        lay.addLayout(form)
        self.msg = _hint("", "Warning")
        lay.addWidget(self.msg)
        self.bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        self.bb.button(QDialogButtonBox.StandardButton.Ok).setText("Create")
        self.bb.accepted.connect(self.accept)
        self.bb.rejected.connect(self.reject)
        lay.addWidget(self.bb)
        for w in (self.name, self.loc):
            w.textChanged.connect(self._validate)
        self.fmt.currentIndexChanged.connect(self._validate)
        self._validate()
        self.setMinimumWidth(480)

    def _browse(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "Save Archive In", self.loc.text())
        if d:
            self.loc.setText(d)

    def target(self) -> str:
        return os.path.join(os.path.expanduser(self.loc.text().strip()),
                            f"{self.name.text().strip()}{self.fmt.currentData()}")

    def _validate(self) -> None:
        t = self.target()
        problem = ""
        if not self.name.text().strip() or "/" in self.name.text():
            problem = "Enter a valid name."
        elif not os.path.isdir(os.path.dirname(t)):
            problem = "That folder does not exist."
        elif os.path.exists(t):
            problem = f"{os.path.basename(t)} already exists."
        self.msg.setText(problem)
        self.bb.button(QDialogButtonBox.StandardButton.Ok).setEnabled(not problem)


# =============================================================================== about


class AboutDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"About {APP_NAME}")
        lay = QVBoxLayout(self)
        lay.setSpacing(10)
        logo = QLabel()
        logo.setPixmap(app_icon().pixmap(96, 96))
        logo.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(logo)
        name = QLabel(APP_NAME)
        f = name.font()
        f.setPointSizeF(max(14.0, f.pointSizeF() * 1.8))
        f.setWeight(QFont.Weight.DemiBold)
        name.setFont(f)
        name.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(name)
        ver = _hint(f"Version {__version__}  ·  {updater.describe_install()}")
        ver.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(ver)
        desc = QLabel("A fast file manager for Linux with drive management,\n"
                      "split panes, tabs and local semantic search.")
        desc.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(desc)
        link = QLabel(f'<a href="{HOMEPAGE}">{HOMEPAGE.replace("https://", "")}</a>')
        link.setOpenExternalLinks(True)
        link.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(link)
        lic = _hint("Released under the MIT License.")
        lic.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(lic)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        self.setMinimumWidth(420)


# =============================================================================== updates


class UpdateDialog(QDialog):
    _checked = pyqtSignal(object, str)          # Release | None, error
    _progress = pyqtSignal(str, float)
    _finished = pyqtSignal(str, str)            # message, error

    def __init__(self, release=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Software Update")
        self.release = release
        self.kind = updater.install_type()
        lay = QVBoxLayout(self)
        head = QHBoxLayout()
        logo = QLabel()
        logo.setPixmap(app_icon().pixmap(48, 48))
        head.addWidget(logo)
        self.title = _title("Checking for updates…")
        head.addWidget(self.title, 1)
        lay.addLayout(head)
        self.sub = _hint(f"Installed: {__version__} ({updater.describe_install(self.kind)})")
        lay.addWidget(self.sub)
        self.notes = QTextBrowser()
        self.notes.setOpenExternalLinks(True)
        self.notes.hide()
        lay.addWidget(self.notes, 1)
        self.bar = QProgressBar()
        self.bar.setRange(0, 1000)
        self.bar.hide()
        lay.addWidget(self.bar)
        self.status = _hint("")
        lay.addWidget(self.status)
        row = QHBoxLayout()
        self.btn_rollback = QPushButton("Restore Previous Version")
        self.btn_rollback.setVisible(self.kind == "managed")
        self.btn_rollback.clicked.connect(self._rollback)
        row.addWidget(self.btn_rollback)
        row.addStretch(1)
        self.btn_close = QPushButton("Close")
        self.btn_close.clicked.connect(self.reject)
        self.btn_install = QPushButton("Install Update")
        self.btn_install.setDefault(True)
        self.btn_install.hide()
        self.btn_install.clicked.connect(self._install)
        self.btn_restart = QPushButton("Restart Now")
        self.btn_restart.hide()
        self.btn_restart.clicked.connect(self._restart)
        row.addWidget(self.btn_close)
        row.addWidget(self.btn_install)
        row.addWidget(self.btn_restart)
        lay.addLayout(row)
        self._checked.connect(self._on_checked)
        self._progress.connect(self._on_progress)
        self._finished.connect(self._on_finished)
        self.resize(560, 460 if release else 220)
        if release is not None:
            self._on_checked(release, "")
        else:
            QTimer.singleShot(0, self._check)

    def _check(self) -> None:
        if not updater.repo_configured():
            self._on_checked(None, "Updates are not configured for this build (no GitHub repository set).")
            return

        def work():
            try:
                rel = updater.check_latest()
                self._checked.emit(rel, "")
            except updater.UpdateError as exc:
                self._checked.emit(None, str(exc))
        threading.Thread(target=work, daemon=True).start()

    def _on_checked(self, rel, error: str) -> None:
        if error:
            self.title.setText("Could not check for updates")
            self.status.setText(error)
            return
        self.release = rel
        if not updater.is_newer(rel.version):
            self.title.setText(f"{APP_NAME} is up to date")
            self.status.setText(f"Latest release: {rel.version}")
            return
        self.title.setText(f"{APP_NAME} {rel.version} is available")
        self.notes.setMarkdown(f"## {rel.name or rel.tag}\n\n{rel.notes or '_No release notes._'}\n\n"
                               f"[View on GitHub]({rel.url})")
        self.notes.show()
        self.resize(max(self.width(), 560), 460)
        if self.kind == "package":
            self.status.setText("Aether was installed with your package manager. Update it the same way, "
                                "for example: <code>yay -Syu aether</code>")
        elif self.kind == "managed" and not rel.tarball_url:
            self.status.setText("This release has no downloadable package yet.")
        else:
            self.btn_install.show()
            self.btn_install.setText("Update with git pull" if self.kind == "git" else "Install Update")

    def _install(self) -> None:
        self.btn_install.setEnabled(False)
        self.btn_rollback.setEnabled(False)
        self.bar.show()
        rel = self.release

        def work():
            try:
                msg = updater.apply(rel, lambda text, frac: self._progress.emit(text, frac))
                self._finished.emit(msg, "")
            except updater.UpdateError as exc:
                self._finished.emit("", str(exc))
        threading.Thread(target=work, daemon=True).start()

    def _on_progress(self, text: str, frac: float) -> None:
        self.status.setText(text)
        self.bar.setValue(int(max(0.0, min(1.0, frac)) * 1000))

    def _on_finished(self, msg: str, error: str) -> None:
        self.bar.hide()
        if error:
            self.status.setObjectName("Error")
            self.status.setStyleSheet("")
            self.status.setText(f"Update failed: {error}\nYour current version was not changed.")
            self.btn_install.setEnabled(True)
            self.btn_rollback.setEnabled(True)
            return
        self.title.setText("Update installed")
        self.status.setText(msg + "\nRestart Aether to start using the new version.")
        self.btn_install.hide()
        self.btn_restart.show()
        self.btn_restart.setDefault(True)

    def _rollback(self) -> None:
        if QMessageBox.question(self, "Restore Previous Version",
                                "Switch back to the version that was installed before the last update?") != \
                QMessageBox.StandardButton.Yes:
            return
        try:
            msg = updater.rollback()
        except updater.UpdateError as exc:
            QMessageBox.warning(self, "Restore Previous Version", str(exc))
            return
        self.status.setText(msg + "\nRestart Aether to use it.")
        self.btn_restart.show()

    def _restart(self) -> None:
        from aether.ui import restart_app
        restart_app()


# =============================================================================== text viewer


class TextDialog(QDialog):
    """Read-only text (command output, error details)."""

    def __init__(self, title: str, text: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        lay = QVBoxLayout(self)
        view = QPlainTextEdit(text)
        view.setReadOnly(True)
        f = QFont("monospace")
        f.setStyleHint(QFont.StyleHint.Monospace)
        view.setFont(f)
        lay.addWidget(view)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        self.resize(640, 420)


__all__ = ["NameDialog", "ConflictDialog", "PropertiesDialog", "BatchRenameDialog", "OpenWithDialog",
           "PassphraseDialog", "CompressDialog", "AboutDialog", "UpdateDialog", "TextDialog", "mime_of"]
