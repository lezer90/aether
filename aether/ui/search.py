"""Search inside a pane: file names (fast, recursive) and file contents (semantic, via the index).
Also the clipboard history view."""

from __future__ import annotations

import fnmatch
import html
import os
import shutil
import subprocess
import threading
import time

from PyQt6.QtCore import QObject, QRectF, QSize, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QFont, QPainter, QTextDocument
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QPushButton,
    QStyle,
    QStyledItemDelegate,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from aether.ui.icons import icon
from aether.ui.pane import human_size
from aether.ui.theme import colors

ROLE = Qt.ItemDataRole.UserRole
MAX_NAME_RESULTS = 5000


class _Bridge(QObject):
    names = pyqtSignal(int, list, bool)       # generation, [(path, is_dir, size, mtime)], done
    content = pyqtSignal(int, list, str)      # generation, results, error


def _find_files(root: str, pattern: str, hidden: bool, cancel: threading.Event, emit) -> None:
    """Prefer fd (very fast, respects nothing but hidden); fall back to os.walk."""
    pat = pattern.strip()
    glob = any(ch in pat for ch in "*?[")
    batch: list[tuple] = []
    count = 0
    last = time.monotonic()

    def add(path: str) -> bool:
        nonlocal count, last, batch
        try:
            st = os.lstat(path)
            is_dir = os.path.isdir(path) and not os.path.islink(path)
            batch.append((path, is_dir, 0 if is_dir else st.st_size, st.st_mtime))
        except OSError:
            return True
        count += 1
        if time.monotonic() - last > 0.15:
            emit(batch, False)
            batch, last = [], time.monotonic()
        return count < MAX_NAME_RESULTS and not cancel.is_set()

    fd = shutil.which("fd") or shutil.which("fdfind")
    if fd:
        argv = [fd, "--absolute-path", "--color", "never", "--no-ignore", "--ignore-case"]
        if hidden:
            argv.append("--hidden")
        argv += (["--glob", pat] if glob else ["--fixed-strings", pat]) + [".", root]
        try:
            proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
            for line in proc.stdout:
                if not add(line.rstrip("\n").rstrip("/")):
                    break
            proc.kill()
            proc.wait()
            emit(batch, True)
            return
        except OSError:
            pass
    low = pat.lower()
    for dirpath, dirnames, filenames in os.walk(root):
        if cancel.is_set():
            break
        if not hidden:
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            filenames = [f for f in filenames if not f.startswith(".")]
        for name in [*dirnames, *filenames]:
            ok = fnmatch.fnmatch(name.lower(), low) if glob else low in name.lower()
            if ok and not add(os.path.join(dirpath, name)):
                emit(batch, True)
                return
    emit(batch, True)


class ResultDelegate(QStyledItemDelegate):
    """Content hit: title + location line + a few lines of the matching text."""

    def __init__(self, theme: str, parent=None):
        super().__init__(parent)
        self.theme = theme

    def sizeHint(self, option, index) -> QSize:  # noqa: N802
        return QSize(option.rect.width(), 86)

    def paint(self, painter: QPainter, option, index) -> None:
        r = index.data(ROLE)
        if r is None:
            return super().paint(painter, option, index)
        c = colors(self.theme)
        painter.save()
        rect = option.rect.adjusted(6, 3, -6, -3)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if option.state & QStyle.StateFlag.State_Selected:
            painter.setBrush(QColor(c["highlight"]))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRoundedRect(rect, 6, 6)
        elif option.state & QStyle.StateFlag.State_MouseOver:
            painter.setBrush(QColor(c["alt"]))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRoundedRect(rect, 6, 6)
        score = "" if r.score is None else f"{round(r.score * 100)}%"
        where = r.path if r.category != "clipboard" else time.strftime("%Y-%m-%d %H:%M", time.localtime(r.timestamp))
        if r.line and r.category != "clipboard":
            where += f":{r.line}"
        snippet = html.escape(" ".join(r.text.split())[:260])
        doc = QTextDocument()
        f = QFont(option.font)
        doc.setDefaultFont(f)
        doc.setHtml(
            f"<div style='color:{c['text']}'><b>{html.escape(r.title)}</b>"
            f"<span style='color:{c['gold']}'>&nbsp;&nbsp;{score}</span></div>"
            f"<div style='color:{c['muted']}; font-size:small'>{html.escape(where)}</div>"
            f"<div style='color:{c['faint']}'>{snippet}</div>")
        doc.setTextWidth(rect.width() - 16)
        painter.translate(rect.left() + 8, rect.top() + 4)
        doc.drawContents(painter, QRectF(0, 0, rect.width() - 16, rect.height() - 6))
        painter.restore()


class SearchView(QWidget):
    """Hosted inside a FilePane while a search is active."""

    open_path = pyqtSignal(str, int)          # path, line (0 = none)
    reveal_path = pyqtSignal(str)
    closed = pyqtSignal()
    message = pyqtSignal(str)

    def __init__(self, cfg, backend_getter, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self.backend_getter = backend_getter
        self.root = os.path.expanduser("~")
        self.gen = 0
        self.cancel = threading.Event()
        self.bridge = _Bridge()
        self.bridge.names.connect(self._on_names)
        self.bridge.content.connect(self._on_content)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        bar = QFrame()
        bar.setObjectName("FilterBar")
        bl = QHBoxLayout(bar)
        bl.setContentsMargins(8, 6, 8, 6)
        self.query = QLineEdit()
        self.query.setClearButtonEnabled(True)
        self.query.textChanged.connect(lambda _: self.timer.start())
        self.query.returnPressed.connect(self._run)
        bl.addWidget(self.query, 1)
        self.mode_names = QPushButton("File Names")
        self.mode_content = QPushButton("All Semantic")
        self.mode_code = QPushButton("Code")
        self.mode_notes = QPushButton("Notes & PDFs")
        group = QButtonGroup(self)
        for b in (self.mode_names, self.mode_content, self.mode_code, self.mode_notes):
            b.setCheckable(True)
            group.addButton(b)
            bl.addWidget(b)
        self.mode_names.setChecked(True)
        group.buttonClicked.connect(lambda _: self._mode_changed())
        self.hidden = QCheckBox("Hidden")
        self.hidden.toggled.connect(lambda _: self._run())
        bl.addWidget(self.hidden)
        lay.addWidget(bar)
        self.scope = QLabel()
        self.scope.setObjectName("PaneStatus")
        lay.addWidget(self.scope)

        self.names = QTreeWidget()
        self.names.setHeaderLabels(["Name", "Folder", "Size", "Modified"])
        self.names.setRootIsDecorated(False)
        self.names.setUniformRowHeights(True)
        self.names.setAlternatingRowColors(True)
        self.names.setSortingEnabled(True)
        self.names.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.names.header().resizeSection(0, 280)
        self.names.header().resizeSection(1, 360)
        self.names.itemActivated.connect(lambda it, _c: self.open_path.emit(it.data(0, ROLE), 0))
        self.names.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.names.customContextMenuRequested.connect(self._names_menu)
        lay.addWidget(self.names, 1)

        self.content = QListWidget()
        self.content.setItemDelegate(ResultDelegate(cfg.theme, self.content))
        self.content.setMouseTracking(True)
        self.content.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.content.itemActivated.connect(self._content_activated)
        self.content.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.content.customContextMenuRequested.connect(self._content_menu)
        lay.addWidget(self.content, 1)
        self.content.hide()

        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.setInterval(max(120, int(cfg.search_debounce_ms)))
        self.timer.timeout.connect(self._run)
        self.clipboard_mode = False

    # ------------------------------------------------------------------ public
    def start(self, root: str, content: bool = False, text: str = "", category: str = "all") -> None:
        self.clipboard_mode = False
        self.root = root or os.path.expanduser("~")
        if not content:
            self.mode_names.setChecked(True)
        elif category == "code":
            self.mode_code.setChecked(True)
        elif category == "notes":
            self.mode_notes.setChecked(True)
        else:
            self.mode_content.setChecked(True)
        for b in (self.mode_names, self.mode_content, self.mode_code, self.mode_notes):
            b.show()
        self.hidden.setVisible(not content)
        self._mode_changed()
        if text:
            self.query.setText(text)
        self.query.setFocus()
        self.query.selectAll()

    def start_clipboard(self) -> None:
        self.clipboard_mode = True
        for b in (self.mode_names, self.mode_content, self.mode_code, self.mode_notes):
            b.hide()
        self.hidden.hide()
        self.names.hide()
        self.content.show()
        self.query.setPlaceholderText("Search your clipboard history…")
        self.query.clear()
        self._run()
        self.query.setFocus()

    def stop(self) -> None:
        self.cancel.set()
        self.gen += 1

    # ------------------------------------------------------------------ internals
    def _is_semantic(self) -> bool:
        return self.mode_content.isChecked() or self.mode_code.isChecked() or self.mode_notes.isChecked()

    def _selected_category(self):
        if self.mode_code.isChecked():
            return "code"
        if self.mode_notes.isChecked():
            return ["notes", "pdf"]
        return None

    def _mode_changed(self) -> None:
        content = self._is_semantic()
        self.names.setVisible(not content)
        self.content.setVisible(content)
        self.hidden.setVisible(not content)
        if content:
            self.query.setPlaceholderText("Describe what you are looking for, e.g. “function that verifies passwords”")
        else:
            self.query.setPlaceholderText(f"Find files and folders in {self.root} (wildcards like *.pdf work)")
        self._run()

    def _run(self) -> None:
        self.timer.stop()
        self.cancel.set()
        self.cancel = threading.Event()
        self.gen += 1
        gen, text = self.gen, self.query.text().strip()
        if self.clipboard_mode:
            self._run_content(gen, text, clipboard=True)
            return
        if self._is_semantic():
            self.content.clear()
            if text:
                self._run_content(gen, text, category=self._selected_category())
            else:
                self.scope.setText("Searches the folders indexed in Settings → Content Search")
            return
        self.names.clear()
        if not text:
            self.scope.setText(f"Searching in {self.root}")
            return
        self.scope.setText(f"Searching for “{text}” in {self.root}…")
        cancel, hidden, root = self.cancel, self.hidden.isChecked(), self.root
        threading.Thread(target=_find_files, daemon=True,
                         args=(root, text, hidden, cancel,
                               lambda rows, done: self.bridge.names.emit(gen, rows, done))).start()

    def _on_names(self, gen: int, rows: list, done: bool) -> None:
        if gen != self.gen:
            return
        self.names.setSortingEnabled(False)
        for path, is_dir, size, mtime in rows:
            it = QTreeWidgetItem([os.path.basename(path), os.path.dirname(path), "" if is_dir else human_size(size),
                                  time.strftime("%Y-%m-%d %H:%M", time.localtime(mtime))])
            it.setIcon(0, icon("folder") if is_dir else _mime_icon(path))
            it.setData(0, ROLE, path)
            it.setData(2, ROLE, size)
            it.setToolTip(0, path)
            self.names.addTopLevelItem(it)
        self.names.setSortingEnabled(True)
        n = self.names.topLevelItemCount()
        if done:
            more = " (stopped at the limit; refine your search)" if n >= MAX_NAME_RESULTS else ""
            self.scope.setText(f"{n} result{'s' if n != 1 else ''} for “{self.query.text().strip()}” "
                               f"in {self.root}{more}")
        else:
            self.scope.setText(f"Searching… {n} found so far")

    def _run_content(self, gen: int, text: str, clipboard: bool = False, category=None) -> None:
        backend = self.backend_getter()
        if backend is None:
            self.content.clear()
            self.scope.setText("Content search is starting up or turned off (Settings → Content Search).")
            return
        self.scope.setText("Searching…")

        def work():
            try:
                if clipboard and not text:
                    res = backend.clipboard_history(200)
                else:
                    cat = "clipboard" if clipboard else category
                    res = backend.search(text, cat, int(self.cfg.search_limit))
                    if not clipboard:
                        res = [r for r in res if r.category != "clipboard"]
                self.bridge.content.emit(gen, res, "")
            except Exception as exc:  # noqa: BLE001
                self.bridge.content.emit(gen, [], str(exc))
        threading.Thread(target=work, daemon=True).start()

    def _on_content(self, gen: int, results: list, error: str) -> None:
        if gen != self.gen:
            return
        self.content.clear()
        if error:
            self.scope.setText(f"Search failed: {error}")
            return
        for r in results:
            it = QListWidgetItem()
            it.setData(ROLE, r)
            self.content.addItem(it)
        offline = results and all(r.score is None for r in results)
        n = len(results)
        what = "clipboard entries" if self.clipboard_mode else "matches"
        self.scope.setText(f"{n} {what}" + (" — keyword matches only (Ollama is not running)" if offline else ""))
        if n:
            self.content.setCurrentRow(0)

    def _content_activated(self, it: QListWidgetItem) -> None:
        r = it.data(ROLE)
        if r is None:
            return
        if r.category == "clipboard":
            from PyQt6.QtWidgets import QApplication
            backend = self.backend_getter()
            if backend is not None:
                try:
                    backend.skip_clipboard(r.text)
                except Exception:  # noqa: BLE001
                    pass
            QApplication.clipboard().setText(r.text)
            self.message.emit("Copied to the clipboard")
        else:
            self.open_path.emit(r.path, r.line or 0)

    def _names_menu(self, pos) -> None:
        it = self.names.itemAt(pos)
        if not it:
            return
        path = it.data(0, ROLE)
        m = QMenu(self)
        m.addAction(icon("document-open"), "Open", lambda: self.open_path.emit(path, 0))
        m.addAction(icon("folder-open"), "Open Containing Folder", lambda: self.reveal_path.emit(path))
        m.addAction(icon("edit-copy"), "Copy Location", lambda: _copy_text(path))
        m.exec(self.names.viewport().mapToGlobal(pos))

    def _content_menu(self, pos) -> None:
        it = self.content.itemAt(pos)
        if not it:
            return
        r = it.data(ROLE)
        m = QMenu(self)
        if r.category == "clipboard":
            m.addAction(icon("edit-copy"), "Copy", lambda: self._content_activated(it))
            m.addAction(icon("edit-delete"), "Remove from History", lambda: self._delete_entry(r))
        else:
            m.addAction(icon("document-open"), "Open", lambda: self.open_path.emit(r.path, r.line or 0))
            m.addAction(icon("folder-open"), "Open Containing Folder", lambda: self.reveal_path.emit(r.path))
            m.addAction(icon("edit-copy"), "Copy Location", lambda: _copy_text(r.path))
        m.exec(self.content.viewport().mapToGlobal(pos))

    def _delete_entry(self, r) -> None:
        backend = self.backend_getter()
        if backend is not None:
            try:
                backend.delete_entry(r.id)
            except Exception as exc:  # noqa: BLE001
                self.message.emit(f"Could not remove: {exc}")
        self._run()

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() == Qt.Key.Key_Escape:
            self.closed.emit()
            return
        if event.key() == Qt.Key.Key_Down and self.query.hasFocus():
            (self.content if self.content.isVisible() else self.names).setFocus()
            return
        super().keyPressEvent(event)


def _copy_text(text: str) -> None:
    from PyQt6.QtWidgets import QApplication
    QApplication.clipboard().setText(text)


def _mime_icon(path: str):
    from aether.ui.dialogs import mime_of
    ic = icon(mime_of(path).iconName())
    return ic if not ic.isNull() else icon("text-x-generic")
