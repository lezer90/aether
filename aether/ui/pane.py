"""A single file browser pane: location bar, file views, filter bar, trash view and status line."""

from __future__ import annotations

import os
import shutil
import time

from PyQt6.QtCore import QDir, QEvent, QItemSelectionModel, QModelIndex, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QFileSystemModel
from PyQt6.QtWidgets import (
    QCompleter,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from aether import archives, trash
from aether.ui.canvas import SpatialCanvasView
from aether.ui.icons import icon
from aether.ui.views import CompactView, DetailsView, FileModel, IconView

TRASH = "trash:"
SEARCH = "search:"


def human_size(n: int) -> str:
    v = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if v < 1024 or unit == "TiB":
            return f"{int(v)} {unit}" if unit == "B" else f"{v:.1f} {unit}"
        v /= 1024
    return f"{n} B"


# =============================================================================== breadcrumb


class Breadcrumb(QFrame):
    navigate = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("Breadcrumb")
        self.setFixedHeight(32)
        self.location = ""
        layout = QHBoxLayout(self)
        layout.setContentsMargins(4, 0, 4, 0)
        layout.setSpacing(0)
        self.stack = QStackedWidget()
        layout.addWidget(self.stack)

        self.crumbs_area = QScrollArea()
        self.crumbs_area.setFrameShape(QFrame.Shape.NoFrame)
        self.crumbs_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.crumbs_area.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.crumbs_area.setWidgetResizable(True)
        self.crumbs_area.setStyleSheet("background: transparent;")
        self.crumbs = QWidget()
        self.crumbs_layout = QHBoxLayout(self.crumbs)
        self.crumbs_layout.setContentsMargins(0, 0, 0, 0)
        self.crumbs_layout.setSpacing(0)
        self.crumbs_area.setWidget(self.crumbs)
        self.stack.addWidget(self.crumbs_area)

        self.edit = QLineEdit()
        self.edit.setFrame(False)
        self.edit.setStyleSheet("border: none; background: transparent;")
        self.edit.returnPressed.connect(self._commit)
        dirs = QFileSystemModel(self)
        dirs.setRootPath("/")
        dirs.setFilter(QDir.Filter.AllDirs | QDir.Filter.NoDotAndDotDot | QDir.Filter.Hidden)
        comp = QCompleter(dirs, self)
        comp.setCompletionMode(QCompleter.CompletionMode.PopupCompletion)
        self.edit.setCompleter(comp)
        self.stack.addWidget(self.edit)

        self.crumbs.installEventFilter(self)
        self.edit.installEventFilter(self)

    def set_location(self, location: str) -> None:
        self.location = location
        while self.crumbs_layout.count():
            item = self.crumbs_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        parts: list[tuple[str, str, str]] = []  # (label, target, icon)
        if location == TRASH:
            parts = [("Trash", TRASH, "user-trash")]
        elif location.startswith(SEARCH):
            parts = [("Search Results", location, "edit-find")]
        elif archives.parse_archive_uri(location) is not None:
            arc, inner = archives.parse_archive_uri(location)
            parent_dir = os.path.dirname(arc)
            parts.append((os.path.basename(parent_dir) or "/", parent_dir, "folder"))
            parts.append((os.path.basename(arc), archives.make_archive_uri(arc, ""), "application-x-archive"))
            if inner:
                cur_inner = ""
                for seg in inner.split("/"):
                    cur_inner = f"{cur_inner}/{seg}" if cur_inner else seg
                    parts.append((seg, archives.make_archive_uri(arc, cur_inner), ""))
        else:
            home = os.path.expanduser("~")
            if location == home or location.startswith(home + os.sep):
                parts.append(("Home", home, "go-home"))
                rest = location[len(home):].strip(os.sep)
                base = home
            else:
                parts.append(("Root", "/", "folder-root"))
                rest = location.strip(os.sep)
                base = "/"
            for seg in [s for s in rest.split(os.sep) if s]:
                base = os.path.join(base, seg)
                parts.append((seg, base, ""))
        for i, (label, target, ic) in enumerate(parts):
            if i:
                sep = QLabel("›")
                sep.setObjectName("CrumbSep")
                self.crumbs_layout.addWidget(sep)
            btn = QToolButton()
            btn.setObjectName("Crumb")
            btn.setText(label)
            btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon if ic else
                                   Qt.ToolButtonStyle.ToolButtonTextOnly)
            if ic:
                btn.setIcon(icon(ic))
            btn.setAutoRaise(True)
            btn.setProperty("current", i == len(parts) - 1)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _=False, t=target: self.navigate.emit(t))
            self.crumbs_layout.addWidget(btn)
        self.crumbs_layout.addStretch(1)
        QTimer.singleShot(0, lambda: self.crumbs_area.horizontalScrollBar().setValue(
            self.crumbs_area.horizontalScrollBar().maximum()))
        if self.stack.currentWidget() is self.edit:
            self.edit.setText(self._display(location))

    @staticmethod
    def _display(location: str) -> str:
        if location == TRASH:
            return "trash:/"
        if location.startswith(SEARCH):
            return ""
        return location

    def start_editing(self) -> None:
        self.edit.setText(self._display(self.location))
        self.stack.setCurrentWidget(self.edit)
        self.setProperty("active", True)
        self.style().polish(self)
        self.edit.setFocus()
        self.edit.selectAll()

    def stop_editing(self) -> None:
        self.stack.setCurrentWidget(self.crumbs_area)
        self.setProperty("active", False)
        self.style().polish(self)

    def _commit(self) -> None:
        text = self.edit.text().strip()
        self.stop_editing()
        if not text:
            return
        if text.lower() in ("trash:", "trash:/", "trash:///"):
            self.navigate.emit(TRASH)
            return
        if text.startswith("file://"):
            from urllib.parse import unquote
            text = unquote(text[7:])
        path = os.path.normpath(os.path.expandvars(os.path.expanduser(text)))
        if not os.path.isabs(path) and self.location and not self.location.endswith(":"):
            path = os.path.normpath(os.path.join(self.location, path))
        self.navigate.emit(path)

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        if obj is getattr(self, "edit", None):
            if event.type() == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape:
                self.stop_editing()
                return True
            if event.type() == QEvent.Type.FocusOut and not (self.edit.completer().popup().isVisible()):
                self.stop_editing()
        elif obj is getattr(self, "crumbs", None) and event.type() == QEvent.Type.MouseButtonPress:
            self.start_editing()
            return True
        return super().eventFilter(obj, event)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        self.start_editing()


# =============================================================================== trash view


class TrashView(QTreeWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setHeaderLabels(["Name", "Original Location", "Deleted"])
        self.setRootIsDecorated(False)
        self.setAlternatingRowColors(True)
        self.setUniformRowHeights(True)
        self.setSortingEnabled(True)
        self.setSelectionMode(QTreeWidget.SelectionMode.ExtendedSelection)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.header().resizeSection(0, 260)
        self.header().resizeSection(1, 340)
        self.items: list[trash.TrashItem] = []

    def reload(self) -> None:
        self.clear()
        self.items = trash.list_items()
        for it in self.items:
            row = QTreeWidgetItem([it.name, os.path.dirname(it.original), it.deleted.replace("T", " ")])
            row.setIcon(0, icon("folder") if os.path.isdir(it.trashed) and not os.path.islink(it.trashed)
                        else icon("text-x-generic"))
            row.setData(0, Qt.ItemDataRole.UserRole, it)
            row.setToolTip(0, it.original)
            self.addTopLevelItem(row)
        self.sortItems(2, Qt.SortOrder.DescendingOrder)

    def selected_items(self) -> list[trash.TrashItem]:
        return [i.data(0, Qt.ItemDataRole.UserRole) for i in self.selectedItems()]


# =============================================================================== pane


class FilePane(QWidget):
    location_changed = pyqtSignal(str)
    open_file = pyqtSignal(str)
    open_in_new_tab = pyqtSignal(str)
    context_menu = pyqtSignal(object, list, bool)      # global pos, paths, on_background
    trash_context_menu = pyqtSignal(object)
    drop_requested = pyqtSignal(list, str, str)
    rename_requested = pyqtSignal(str, str)
    focused = pyqtSignal(object)
    selection_changed = pyqtSignal()
    peek_requested = pyqtSignal(list)
    launcher_requested = pyqtSignal()
    git_status_changed = pyqtSignal(object)
    error = pyqtSignal(str)

    MODES = ("icons", "compact", "details")

    def __init__(self, cfg, thumbs, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self.location = ""
        self.history: list[str] = []
        self.future: list[str] = []
        self.view_mode = cfg.view_mode
        self.canvas_mode = False
        self.icon_size = cfg.icon_size
        self.show_hidden = cfg.show_hidden
        self.single_click = cfg.single_click
        self._pending_select: list[str] = []
        self._pending_until = 0.0
        self._last_selection: dict[str, str] = {}   # remember the selected child per folder (for "go up")
        self._status_timer = QTimer(self)
        self._status_timer.setSingleShot(True)
        self._status_timer.setInterval(120)
        self._status_timer.timeout.connect(self.update_status)

        self.model = FileModel(thumbs, self)
        self.model.show_thumbnails = cfg.show_thumbnails
        self.model.set_hidden(self.show_hidden)
        self.model.rename_requested.connect(self.rename_requested)
        self.model.directoryLoaded.connect(self._on_loaded)
        self.model.rowsInserted.connect(lambda *_: self._schedule_status())
        self.model.rowsRemoved.connect(lambda *_: self._schedule_status())
        self.model.modelReset.connect(self._schedule_status)
        self.model.git_status_ready.connect(self.git_status_changed)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        top = QHBoxLayout()
        top.setContentsMargins(6, 6, 6, 6)
        self.crumb = Breadcrumb()
        self.crumb.navigate.connect(self.navigate)
        top.addWidget(self.crumb)
        layout.addLayout(top)

        self.stack = QStackedWidget()
        self.views = {"icons": IconView(), "compact": CompactView(), "details": DetailsView()}
        for v in self.views.values():
            v.setModel(self.model)
            v.activated.connect(self._on_activated)
            v.clicked.connect(self._on_clicked)
            v.customContextMenuRequested.connect(lambda pos, view=v: self._on_context(view, pos))
            v.drop_requested.connect(self.drop_requested)
            v.selectionModel().selectionChanged.connect(lambda *_: self._on_selection())
            self.stack.addWidget(v)
        self.trash_view = TrashView()
        self.trash_view.customContextMenuRequested.connect(
            lambda pos: self.trash_context_menu.emit(self.trash_view.viewport().mapToGlobal(pos)))
        self.stack.addWidget(self.trash_view)
        self.placeholder = QLabel()
        self.placeholder.setObjectName("Placeholder")
        self.placeholder.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.placeholder.setWordWrap(True)
        self.stack.addWidget(self.placeholder)
        self.search_host = QWidget()  # the main window docks the search view here when searching
        self.search_host.setLayout(QVBoxLayout())
        self.search_host.layout().setContentsMargins(0, 0, 0, 0)
        self.stack.addWidget(self.search_host)

        self.canvas = SpatialCanvasView(cfg.theme)
        self.canvas.open_path.connect(self._on_canvas_open)
        self.canvas.selection_changed.connect(self._on_selection)
        self.canvas.context_menu.connect(self.context_menu)
        self.stack.addWidget(self.canvas)
        layout.addWidget(self.stack, 1)

        self.filter_bar = QFrame()
        self.filter_bar.setObjectName("FilterBar")
        fl = QHBoxLayout(self.filter_bar)
        fl.setContentsMargins(8, 4, 8, 4)
        fl.addWidget(QLabel("Filter:"))
        self.filter_edit = QLineEdit()
        self.filter_edit.setPlaceholderText("Show only items whose name contains…")
        self.filter_edit.setClearButtonEnabled(True)
        self.filter_edit.textChanged.connect(self._apply_filter)
        self.filter_edit.installEventFilter(self)
        fl.addWidget(self.filter_edit, 1)
        close = QToolButton()
        close.setIcon(icon("dialog-close") if not icon("dialog-close").isNull() else icon("dialog-cancel"))
        close.setAutoRaise(True)
        close.clicked.connect(self.hide_filter)
        fl.addWidget(close)
        self.filter_bar.hide()
        layout.addWidget(self.filter_bar)

        for v in self.views.values():
            v.installEventFilter(self)
            v.viewport().installEventFilter(self)
        self.trash_view.installEventFilter(self)

        self.status = QLabel()
        self.status.setObjectName("PaneStatus")
        self.status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        layout.addWidget(self.status)

        self.set_view_mode(self.view_mode)
        self.set_icon_size(self.icon_size)

    # ------------------------------------------------------------------ properties
    @property
    def view(self):
        return self.views[self.view_mode]

    @property
    def cwd(self) -> str:
        if not self.location or self.location == TRASH or self.location.startswith(SEARCH):
            return ""
        if archives.parse_archive_uri(self.location) is not None:
            return ""
        return self.location

    @property
    def is_archive_view(self) -> bool:
        return archives.parse_archive_uri(self.location) is not None

    @property
    def title(self) -> str:
        if self.location == TRASH:
            return "Trash"
        if self.location.startswith(SEARCH):
            return "Search"
        parsed = archives.parse_archive_uri(self.location)
        if parsed is not None:
            arc, inner = parsed
            return os.path.basename(inner) if inner else os.path.basename(arc)
        if self.location == os.path.expanduser("~"):
            return "Home"
        return os.path.basename(self.location.rstrip(os.sep)) or "/"

    # ------------------------------------------------------------------ navigation
    def navigate(self, location: str, add_history: bool = True, select: str | None = None) -> bool:
        if not location:
            return False
        parsed_arc = archives.parse_archive_uri(location)
        if location not in (TRASH,) and not location.startswith(SEARCH) and parsed_arc is None:
            location = os.path.abspath(location)
            if os.path.isfile(location):
                if archives.is_browsable_archive(location):
                    location = archives.make_archive_uri(location, "")
                    parsed_arc = archives.parse_archive_uri(location)
                else:
                    select = location
                    location = os.path.dirname(location)
            if parsed_arc is None and not os.path.isdir(location):
                self.error.emit(f"“{location}” does not exist")
                return False
        if parsed_arc is not None and not os.path.isfile(parsed_arc[0]):
            self.error.emit(f"Archive “{parsed_arc[0]}” does not exist")
            return False
        if add_history and self.location and self.location != location and not self.location.startswith(SEARCH):
            self.history.append(self.location)
            self.future.clear()
            del self.history[:-100]
        previous = self.location
        self.location = location
        self.crumb.set_location(location)
        self.hide_filter(clear_only=True)
        if location == TRASH:
            self.trash_view.reload()
            self.stack.setCurrentWidget(self.trash_view)
            n = len(self.trash_view.items)
            self.status.setText("Trash is empty" if n == 0 else f"{n} item{'s' if n != 1 else ''} in the trash")
        elif location.startswith(SEARCH):
            self.stack.setCurrentWidget(self.search_host)
        elif parsed_arc is not None:
            for v in self.views.values():
                v.cwd = location
            self.model.set_root_path(location)
            self.canvas_mode = False
            self.stack.setCurrentWidget(self.view)
            self._pending_select = [select] if select else []
            self._pending_until = time.monotonic() + 3
            self._schedule_status()
        else:
            if not os.access(location, os.R_OK | os.X_OK):
                self.placeholder.setText(f"You do not have permission to open\n{location}")
                self.stack.setCurrentWidget(self.placeholder)
                self.status.setText("Permission denied")
            else:
                for v in self.views.values():
                    v.cwd = location
                self.model.set_root_path(location)
                if self.canvas_mode:
                    self.canvas.load_directory(location, self.show_hidden)
                    self.stack.setCurrentWidget(self.canvas)
                else:
                    self.stack.setCurrentWidget(self.view)
                # going up: re-select the folder we came from (like every good file manager)
                target = select or self._last_selection.get(location)
                if previous and os.path.dirname(previous) == location and not select:
                    target = previous
                elif previous and archives.parse_archive_uri(previous) is not None:
                    prev_arc, prev_inner = archives.parse_archive_uri(previous)
                    if not prev_inner and os.path.dirname(prev_arc) == location:
                        target = prev_arc
                self._pending_select = [target] if target else []
                self._pending_until = time.monotonic() + 3
                self._try_pending_select()
                self._schedule_status()
        self.location_changed.emit(location)
        return True

    def back(self) -> None:
        if self.history:
            self.future.append(self.location)
            self.navigate(self.history.pop(), add_history=False)

    def forward(self) -> None:
        if self.future:
            self.history.append(self.location)
            self.navigate(self.future.pop(), add_history=False)

    def up(self) -> None:
        if self.location.startswith(SEARCH) or self.location == TRASH:
            self.back()
            return
        parsed = archives.parse_archive_uri(self.location)
        if parsed is not None:
            arc, inner = parsed
            if inner:
                parent_inner = inner.rsplit("/", 1)[0] if "/" in inner else ""
                self.navigate(archives.make_archive_uri(arc, parent_inner))
            else:
                self.navigate(os.path.dirname(arc), select=arc)
            return
        parent = os.path.dirname(self.location.rstrip(os.sep)) or "/"
        if parent != self.location:
            self.navigate(parent)

    def refresh(self) -> None:
        if self.location == TRASH:
            self.trash_view.reload()
        elif self.is_archive_view:
            self.model.refresh()
        elif self.cwd:
            sel = self.selected_paths()
            self.model.refresh()
            if self.canvas_mode:
                self.canvas.load_directory(self.cwd, self.show_hidden)
            if sel:
                self.select_after_change(sel)

    # ------------------------------------------------------------------ view settings
    def set_view_mode(self, mode: str) -> None:
        if mode not in self.MODES:
            return
        sel = self.selected_paths() if self.location else []
        self.view_mode = mode
        self.canvas_mode = False
        if self.stack.currentWidget() in (*self.views.values(), self.canvas):
            self.stack.setCurrentWidget(self.view)
        self.model.icon_size = self.icon_size if mode == "icons" else 0
        if sel:
            self.select_paths(sel)

    def set_canvas_mode(self, enabled: bool) -> None:
        if not self.cwd:
            return
        self.canvas_mode = enabled
        if enabled:
            self.canvas.load_directory(self.cwd, self.show_hidden)
            self.stack.setCurrentWidget(self.canvas)
            self.canvas.view.setFocus()
        else:
            self.stack.setCurrentWidget(self.view)
            self.view.setFocus()
        self._schedule_status()

    def set_theme(self, theme) -> None:
        self.canvas.theme = theme
        for v in self.views.values():
            d = v.itemDelegate()
            if hasattr(d, "theme"):
                d.theme = theme
            v.viewport().update()

    def set_icon_size(self, size: int) -> None:
        self.icon_size = max(16, min(256, size))
        for v in self.views.values():
            v.set_icon_size(self.icon_size)
        self.model.icon_size = self.icon_size if self.view_mode == "icons" else 0

    def zoom(self, steps: int) -> None:
        sizes = [16, 22, 32, 48, 64, 80, 96, 128, 160, 192, 256]
        cur = min(range(len(sizes)), key=lambda i: abs(sizes[i] - self.icon_size))
        self.set_icon_size(sizes[max(0, min(len(sizes) - 1, cur + steps))])

    def set_show_hidden(self, show: bool) -> None:
        sel = self.selected_paths()
        self.show_hidden = show
        self.model.set_hidden(show)
        self.select_paths(sel)
        self._schedule_status()

    # ------------------------------------------------------------------ selection
    def selected_paths(self) -> list[str]:
        if self.location == TRASH:
            return [i.trashed for i in self.trash_view.selected_items()]
        if self.stack.currentWidget() is self.canvas:
            return self.canvas.selected_paths()
        if self.stack.currentWidget() not in self.views.values():
            return []
        rows = self.view.selectionModel().selectedRows(0)
        return [self.model.path(i) for i in rows]

    def current_path(self) -> str:
        idx = self.view.currentIndex()
        return self.model.path(idx) if idx.isValid() else ""

    def select_paths(self, paths: list[str]) -> None:
        sm = self.view.selectionModel()
        sm.clearSelection()
        first = None
        for p in paths:
            idx = self.model.index_for(p)
            if idx.isValid():
                sm.select(idx, QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows)
                first = first or idx
        if first is not None:
            sm.setCurrentIndex(first, QItemSelectionModel.SelectionFlag.NoUpdate)
            self.view.scrollTo(first)

    def select_after_change(self, paths: list[str]) -> None:
        """Select entries that will appear soon (after a paste, rename, new folder...)."""
        self._pending_select = list(paths)
        self._pending_until = time.monotonic() + 5
        QTimer.singleShot(250, self._try_pending_select)
        QTimer.singleShot(800, self._try_pending_select)

    def _try_pending_select(self) -> None:
        if not self._pending_select or time.monotonic() > self._pending_until:
            return
        found = [p for p in self._pending_select if self.model.index_for(p).isValid()]
        if found:
            self.select_paths(found)
            if len(found) == len(self._pending_select):
                self._pending_select = []
        elif not self.view.currentIndex().isValid():
            first = self.model.index(0, 0)
            if first.isValid():
                self.view.selectionModel().setCurrentIndex(first, QItemSelectionModel.SelectionFlag.NoUpdate)

    def select_all(self) -> None:
        if self.location == TRASH:
            self.trash_view.selectAll()
        else:
            self.view.selectAll()

    def invert_selection(self) -> None:
        sm = self.view.selectionModel()
        for r in range(self.model.rowCount()):
            idx = self.model.index(r, 0)
            sm.select(idx, QItemSelectionModel.SelectionFlag.Toggle | QItemSelectionModel.SelectionFlag.Rows)

    def start_rename(self) -> bool:
        idx = self.view.currentIndex()
        if not idx.isValid() or len(self.selected_paths()) > 1:
            return False
        idx = idx.siblingAtColumn(0)
        self.view.scrollTo(idx)
        self.view.edit(idx)
        return True

    def focus_view(self) -> None:
        w = self.stack.currentWidget()
        (w if w is not self.search_host else self).setFocus()

    # ------------------------------------------------------------------ filter
    def show_filter(self) -> None:
        if not self.cwd:
            return
        self.filter_bar.show()
        self.filter_edit.setFocus()
        self.filter_edit.selectAll()

    def hide_filter(self, clear_only: bool = False) -> None:
        if self.filter_edit.text():
            self.filter_edit.clear()
        if not clear_only:
            self.filter_bar.hide()
            self.focus_view()
        elif not self.filter_edit.hasFocus():
            self.filter_bar.hide()

    def _apply_filter(self, text: str) -> None:
        self.model.set_name_filter(text.strip())
        self._schedule_status()

    # ------------------------------------------------------------------ events
    def _on_loaded(self, path: str) -> None:
        if path == self.location:
            self._try_pending_select()
            self._schedule_status()

    def _on_canvas_open(self, path: str) -> None:
        if os.path.isdir(path) or archives.is_browsable_archive(path):
            self.navigate(path)
        else:
            self.open_file.emit(path)

    def _on_activated(self, index: QModelIndex) -> None:
        if self.single_click:
            return  # handled by _on_clicked
        self._open_index(index)

    def _on_clicked(self, index: QModelIndex) -> None:
        if self.single_click and not (self.app_modifiers() & (Qt.KeyboardModifier.ControlModifier |
                                                              Qt.KeyboardModifier.ShiftModifier)):
            self._open_index(index)

    @staticmethod
    def app_modifiers():
        from PyQt6.QtWidgets import QApplication
        return QApplication.keyboardModifiers()

    def _open_index(self, index: QModelIndex) -> None:
        idx0 = index.siblingAtColumn(0)
        path = self.model.path(idx0)
        if not path:
            return
        if self.model.is_dir(idx0) or (not self.is_archive_view and archives.is_browsable_archive(path)):
            if self.cwd:
                self._last_selection[self.cwd] = path
            self.navigate(path)
        else:
            self.open_file.emit(path)

    def _vim_move(self, delta: int) -> None:
        rows = self.model.rowCount()
        if rows <= 0:
            return
        cur = self.view.currentIndex()
        row = cur.row() if cur.isValid() else (-1 if delta > 0 else rows)
        nxt = max(0, min(rows - 1, row + delta))
        idx = self.model.index(nxt, 0)
        if idx.isValid():
            self.view.selectionModel().select(
                idx, QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Rows,
            )
            self.view.selectionModel().setCurrentIndex(idx, QItemSelectionModel.SelectionFlag.NoUpdate)
            self.view.scrollTo(idx)

    def _on_context(self, view, pos) -> None:
        idx = view.indexAt(pos)
        if idx.isValid() and not view.selectionModel().isSelected(idx):
            view.selectionModel().select(idx, QItemSelectionModel.SelectionFlag.ClearAndSelect |
                                         QItemSelectionModel.SelectionFlag.Rows)
            view.selectionModel().setCurrentIndex(idx, QItemSelectionModel.SelectionFlag.NoUpdate)
        if not idx.isValid():
            view.clearSelection()
        self.context_menu.emit(view.viewport().mapToGlobal(pos), self.selected_paths(), not idx.isValid())

    def _on_selection(self) -> None:
        self._schedule_status()
        self.selection_changed.emit()

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        et = event.type()
        if et == QEvent.Type.FocusIn:
            self.focused.emit(self)
        elif et == QEvent.Type.MouseButtonPress and obj in [v.viewport() for v in self.views.values()]:
            btn = event.button()
            if btn == Qt.MouseButton.BackButton:
                self.back()
                return True
            if btn == Qt.MouseButton.ForwardButton:
                self.forward()
                return True
            if btn == Qt.MouseButton.MiddleButton:
                idx = self.view.indexAt(event.position().toPoint())
                if idx.isValid() and self.model.is_dir(idx):
                    self.open_in_new_tab.emit(self.model.path(idx))
                    return True
        elif et == QEvent.Type.Wheel and obj in [v.viewport() for v in self.views.values()] and \
                event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self.zoom(1 if event.angleDelta().y() > 0 else -1)
            return True
        elif obj is getattr(self, "filter_edit", None) and et == QEvent.Type.KeyPress:
            if event.key() == Qt.Key.Key_Escape:
                self.hide_filter()
                return True
            if event.key() in (Qt.Key.Key_Down, Qt.Key.Key_Return, Qt.Key.Key_Enter):
                self.focus_view()
                return True
        elif et == QEvent.Type.KeyPress and obj in self.views.values():
            k = event.key()
            mods = event.modifiers()
            if k == Qt.Key.Key_Escape:
                if self.filter_bar.isVisible():
                    self.hide_filter()
                    return True
                self.view.clearSelection()
            elif mods == Qt.KeyboardModifier.NoModifier:
                if k == Qt.Key.Key_J:
                    self._vim_move(1)
                    return True
                if k == Qt.Key.Key_K:
                    self._vim_move(-1)
                    return True
                if k == Qt.Key.Key_H:
                    self.up()
                    return True
                if k == Qt.Key.Key_L:
                    idx = self.view.currentIndex()
                    if idx.isValid():
                        self._open_index(idx)
                    return True
                if k == Qt.Key.Key_Space:
                    sel = self.selected_paths()
                    if sel:
                        self.peek_requested.emit(sel)
                        return True
                if k == Qt.Key.Key_Slash:
                    self.launcher_requested.emit()
                    return True
        return super().eventFilter(obj, event)

    # ------------------------------------------------------------------ status line
    def _schedule_status(self) -> None:
        self._status_timer.start()

    def update_status(self) -> None:
        if (not self.cwd and not self.is_archive_view) or \
                self.stack.currentWidget() not in (*self.views.values(), self.canvas):
            return
        dirs, files, total = self.model.stats()
        parts = []
        sel = self.selected_paths()
        if sel:
            size = 0
            for p in sel:
                if archives.parse_archive_uri(p) is not None:
                    idx = self.model.index_for(p)
                    e = self.model.entry(idx)
                    if e and not e.is_dir:
                        size += e.size
                else:
                    try:
                        if not os.path.isdir(p):
                            size += os.lstat(p).st_size
                    except OSError:
                        pass
            parts.append(f"{len(sel)} selected" + (f" ({human_size(size)})" if size else ""))
        else:
            bits = []
            if dirs:
                bits.append(f"{dirs} folder{'s' if dirs != 1 else ''}")
            if files:
                bits.append(f"{files} file{'s' if files != 1 else ''} ({human_size(total)})")
            parts.append(", ".join(bits) or "Empty folder")
        if self.is_archive_view:
            parts.append("Archive VFS")
        elif self.canvas_mode:
            parts.append("Spatial Canvas")
        if self.filter_edit.text():
            parts.append(f"filtered by “{self.filter_edit.text()}”")
        if self.cwd:
            try:
                du = shutil.disk_usage(self.cwd)
                parts.append(f"{human_size(du.free)} free of {human_size(du.total)}")
            except OSError:
                pass
        self.status.setText("   ·   ".join(parts))
