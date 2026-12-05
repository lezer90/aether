"""High-speed virtualized async file model, archive VFS adapter, Git badges, and storage heat-bars."""

from __future__ import annotations

import datetime as _dt
import fnmatch
import logging
import os
import stat
import threading
import time
from dataclasses import dataclass

from PyQt6.QtCore import (
    QAbstractTableModel,
    QFileSystemWatcher,
    QMimeDatabase,
    QModelIndex,
    QObject,
    QRect,
    QSize,
    Qt,
    QTimer,
    pyqtSignal,
)
from PyQt6.QtGui import QColor, QFont, QIcon, QPainter
from PyQt6.QtWidgets import QLineEdit, QStyle, QStyledItemDelegate

from aether import archives, git_radar
from aether.ui.icons import icon
from aether.ui.theme import colors

_MIME = QMimeDatabase()


def mime_of(path: str):
    return _MIME.mimeTypeForFile(path)

log = logging.getLogger(__name__)

ROLE_PATH = Qt.ItemDataRole.UserRole + 1
ROLE_IS_DIR = Qt.ItemDataRole.UserRole + 2
ROLE_GIT_BADGE = Qt.ItemDataRole.UserRole + 3
ROLE_HEAT = Qt.ItemDataRole.UserRole + 4
ROLE_ARCHIVE_ENTRY = Qt.ItemDataRole.UserRole + 5

COLUMNS = ("Name", "Size", "Type", "Modified")

_EXT_ICON_CACHE: dict[str, QIcon] = {}
_MIME_LABEL_CACHE: dict[str, str] = {}


@dataclass
class FileEntry:
    name: str
    path: str
    is_dir: bool
    is_link: bool
    size: int
    mtime: float
    ext: str
    hidden: bool
    is_archive: bool = False
    git_badge: str = ""
    heat: float = 0.0
    dir_bytes: int = 0
    archive_entry: archives.ArchiveEntry | None = None


def _human_size(n: int) -> str:
    v = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if v < 1024 or unit == "TiB":
            return f"{int(v)} {unit}" if unit == "B" else f"{v:.1f} {unit}"
        v /= 1024
    return f"{n} B"


def _fast_icon(entry: FileEntry) -> QIcon:
    if entry.is_dir:
        return icon("folder")
    if entry.is_archive:
        ic = icon("application-x-archive")
        return ic if not ic.isNull() else icon("package-x-generic")
    ext = entry.ext
    if ext:
        cached = _EXT_ICON_CACHE.get(ext)
        if cached is not None:
            return cached
    if entry.path and not entry.path.startswith(archives.ARCHIVE_URI_PREFIX):
        mt = mime_of(entry.path)
        ic = icon(mt.iconName())
        if ic.isNull():
            ic = icon(mt.genericIconName())
        if ic.isNull():
            ic = icon("text-x-generic")
        if ext:
            _EXT_ICON_CACHE[ext] = ic
            _MIME_LABEL_CACHE[ext] = mt.comment() or ext.lstrip(".").upper()
        return ic
    return icon("text-x-generic")


def _fast_type_label(entry: FileEntry) -> str:
    if entry.is_dir:
        return "Folder"
    if entry.is_archive:
        return "Archive"
    if entry.ext and entry.ext in _MIME_LABEL_CACHE:
        return _MIME_LABEL_CACHE[entry.ext]
    if entry.path and not entry.path.startswith(archives.ARCHIVE_URI_PREFIX):
        mt = mime_of(entry.path)
        lbl = mt.comment() or (entry.ext.lstrip(".").upper() + " File" if entry.ext else "File")
        if entry.ext:
            _MIME_LABEL_CACHE[entry.ext] = lbl
        return lbl
    return (entry.ext.lstrip(".").upper() + " File") if entry.ext else "File"


class _Bridge(QObject):
    batch_ready = pyqtSignal(int, list, bool)          # gen, list[FileEntry], done
    git_ready = pyqtSignal(int, object)                # gen, GitStatusInfo
    heat_ready = pyqtSignal(int, dict)                 # gen, {path: (bytes, frac)}


class AsyncFileModel(QAbstractTableModel):
    """Virtualized QAbstractTableModel backed by async scandir / archive VFS workers."""

    rename_requested = pyqtSignal(str, str)
    directoryLoaded = pyqtSignal(str)
    git_status_ready = pyqtSignal(object)

    def __init__(self, thumbs, parent=None):
        super().__init__(parent)
        self.thumbs = thumbs
        self.show_thumbnails = True
        self.icon_size = 64
        self.show_hidden = False
        self.root_location = ""
        self._filter = ""
        self._sort_col = 0
        self._sort_order = Qt.SortOrder.AscendingOrder
        self._all_entries: list[FileEntry] = []
        self._entries: list[FileEntry] = []
        self._row_by_path: dict[str, int] = {}
        self._gen = 0
        self._cancel = threading.Event()
        self._git_info = git_radar.GitStatusInfo()

        self._bridge = _Bridge(self)
        self._bridge.batch_ready.connect(self._on_batch)
        self._bridge.git_ready.connect(self._on_git)
        self._bridge.heat_ready.connect(self._on_heat)
        self.destroyed.connect(self._on_destroyed)

        self._watcher = QFileSystemWatcher(self)
        self._watcher.directoryChanged.connect(self._on_fs_changed)
        self._reload_timer = QTimer(self)
        self._reload_timer.setSingleShot(True)
        self._reload_timer.setInterval(220)
        self._reload_timer.timeout.connect(self.refresh)

        if self.thumbs is not None:
            self.thumbs.ready.connect(self._thumb_ready)

    # ------------------------------------------------------------------ config & navigation
    def set_hidden(self, show: bool) -> None:
        if self.show_hidden != show:
            self.show_hidden = show
            self._rebuild_filtered()

    def set_name_filter(self, text: str) -> None:
        text = text.strip().lower()
        if self._filter != text:
            self._filter = text
            self._rebuild_filtered()

    def set_root_path(self, location: str) -> None:
        self._cancel.set()
        self._cancel = threading.Event()
        self._gen += 1
        gen = self._gen
        cancel = self._cancel
        self.root_location = location

        watched = self._watcher.directories()
        if watched:
            self._watcher.removePaths(watched)
        if location and not location.startswith(archives.ARCHIVE_URI_PREFIX) and os.path.isdir(location):
            self._watcher.addPath(location)

        self.beginResetModel()
        self._all_entries = []
        self._entries = []
        self._row_by_path = {}
        self._git_info = git_radar.GitStatusInfo()
        self.endResetModel()

        if not location:
            return
        parsed = archives.parse_archive_uri(location)
        if parsed is not None:
            arc, inner = parsed
            threading.Thread(
                target=self._scan_archive,
                args=(gen, cancel, arc, inner),
                daemon=True,
            ).start()
        else:
            threading.Thread(
                target=self._scan_dir,
                args=(gen, cancel, location),
                daemon=True,
            ).start()
            threading.Thread(
                target=self._probe_git,
                args=(gen, cancel, location),
                daemon=True,
            ).start()

    def refresh(self) -> None:
        if self.root_location:
            if not self.root_location.startswith(archives.ARCHIVE_URI_PREFIX):
                git_radar.invalidate_git(self.root_location)
            self.set_root_path(self.root_location)

    def _on_destroyed(self) -> None:
        self._cancel.set()

    def _safe_emit(self, attr: str, *args) -> None:
        try:
            getattr(self._bridge, attr).emit(*args)
        except RuntimeError:
            pass

    def _on_fs_changed(self, path: str) -> None:
        if path == self.root_location:
            self._reload_timer.start()

    # ------------------------------------------------------------------ workers
    def _scan_dir(self, gen: int, cancel: threading.Event, location: str) -> None:
        batch: list[FileEntry] = []
        last_emit = time.monotonic()
        try:
            with os.scandir(location) as it:
                for de in it:
                    if cancel.is_set():
                        return
                    try:
                        is_link = de.is_symlink()
                        is_dir = de.is_dir(follow_symlinks=True)
                        st = de.stat(follow_symlinks=False)
                        size = 0 if is_dir else int(st.st_size)
                        mtime = float(st.st_mtime)
                    except OSError:
                        is_link = False
                        is_dir = False
                        size = 0
                        mtime = 0.0
                    name = de.name
                    ext = "" if is_dir else os.path.splitext(name)[1].lower()
                    batch.append(FileEntry(
                        name=name,
                        path=de.path,
                        is_dir=is_dir,
                        is_link=is_link,
                        size=size,
                        mtime=mtime,
                        ext=ext,
                        hidden=name.startswith("."),
                        is_archive=(not is_dir and archives.is_browsable_archive(name)),
                    ))
                    if len(batch) >= 400 and (time.monotonic() - last_emit) >= 0.03:
                        self._safe_emit("batch_ready", gen, batch, False)
                        batch = []
                        last_emit = time.monotonic()
        except OSError as exc:
            log.debug("scandir failed for %s: %s", location, exc)
        if not cancel.is_set():
            self._safe_emit("batch_ready", gen, batch, True)

    def _scan_archive(self, gen: int, cancel: threading.Event, arc: str, inner: str) -> None:
        entries: list[FileEntry] = []
        try:
            items = archives.list_archive_dir(arc, inner)
            for item in items:
                if cancel.is_set():
                    return
                uri = archives.make_archive_uri(arc, item.inner_path)
                ext = "" if item.is_dir else os.path.splitext(item.name)[1].lower()
                entries.append(FileEntry(
                    name=item.name,
                    path=uri,
                    is_dir=item.is_dir,
                    is_link=False,
                    size=item.size,
                    mtime=item.mtime,
                    ext=ext,
                    hidden=item.name.startswith("."),
                    is_archive=False,
                    archive_entry=item,
                ))
        except Exception as exc:  # noqa: BLE001
            log.warning("archive browse failed: %s", exc)
        if not cancel.is_set():
            self._safe_emit("batch_ready", gen, entries, True)

    def _probe_git(self, gen: int, cancel: threading.Event, location: str) -> None:
        if cancel.is_set():
            return
        info = git_radar.inspect_git(location)
        if not cancel.is_set():
            self._safe_emit("git_ready", gen, info)

    def _compute_folder_heat(self, gen: int, cancel: threading.Event, dirs: list[str]) -> None:
        # Bounded shallow size probe (max 4000 files per folder, max 2.5s total) so huge roots never lag
        deadline = time.monotonic() + 2.5
        sizes: dict[str, int] = {}
        for d in dirs[:80]:
            if cancel.is_set() or time.monotonic() > deadline:
                break
            total = 0
            count = 0
            try:
                stack = [d]
                while stack and count < 2000 and time.monotonic() < deadline and not cancel.is_set():
                    cur = stack.pop()
                    try:
                        with os.scandir(cur) as it:
                            for e in it:
                                count += 1
                                try:
                                    if e.is_dir(follow_symlinks=False):
                                        if len(stack) < 200 and not e.name.startswith("."):
                                            stack.append(e.path)
                                    else:
                                        total += e.stat(follow_symlinks=False).st_size
                                except OSError:
                                    pass
                                if count >= 2000:
                                    break
                    except OSError:
                        pass
            except OSError:
                pass
            sizes[d] = total
        if cancel.is_set() or not sizes:
            return
        peak = max(sizes.values()) or 1
        out = {p: (sz, sz / peak) for p, sz in sizes.items() if sz > 0}
        self._safe_emit("heat_ready", gen, out)

    # ------------------------------------------------------------------ bridge slots
    def _on_batch(self, gen: int, batch: list[FileEntry], done: bool) -> None:
        if gen != self._gen:
            return
        if batch:
            self._all_entries.extend(batch)
            self._apply_git_to_entries(batch)
            self._rebuild_filtered()
        if done:
            self.directoryLoaded.emit(self.root_location)
            if not self.root_location.startswith(archives.ARCHIVE_URI_PREFIX):
                dirs = [e.path for e in self._all_entries if e.is_dir and not e.is_link]
                if dirs:
                    threading.Thread(
                        target=self._compute_folder_heat,
                        args=(gen, self._cancel, dirs),
                        daemon=True,
                    ).start()

    def _apply_git_to_entries(self, entries: list[FileEntry]) -> None:
        info = self._git_info
        if not info.root:
            return
        for e in entries:
            if e.is_dir:
                e.git_badge = info.dir_badges.get(os.path.normpath(e.path), "")
            else:
                e.git_badge = info.file_badges.get(os.path.normpath(e.path), "")

    def _on_git(self, gen: int, info: git_radar.GitStatusInfo) -> None:
        if gen != self._gen:
            return
        self._git_info = info
        self.git_status_ready.emit(info)
        if not info.root or not self._entries:
            return
        self._apply_git_to_entries(self._all_entries)
        if self._entries:
            self.dataChanged.emit(
                self.index(0, 0),
                self.index(len(self._entries) - 1, 0),
                [ROLE_GIT_BADGE],
            )

    def _on_heat(self, gen: int, heat_map: dict) -> None:
        if gen != self._gen or not self._entries:
            return
        for e in self._all_entries:
            if e.path in heat_map:
                e.dir_bytes, e.heat = heat_map[e.path]
        self.dataChanged.emit(
            self.index(0, 0),
            self.index(len(self._entries) - 1, 0),
            [ROLE_HEAT, Qt.ItemDataRole.ToolTipRole],
        )

    def _thumb_ready(self, path: str) -> None:
        idx = self.index_for(path)
        if idx.isValid():
            self.dataChanged.emit(idx, idx, [Qt.ItemDataRole.DecorationRole])

    # ------------------------------------------------------------------ filtering & sorting
    def _sort_key(self, e: FileEntry):
        col = self._sort_col
        if col == 1:
            return (0 if e.is_dir else 1, e.dir_bytes if e.is_dir else e.size, e.name.lower())
        if col == 2:
            return (0 if e.is_dir else 1, e.ext, e.name.lower())
        if col == 3:
            return (0 if e.is_dir else 1, e.mtime, e.name.lower())
        return (0 if e.is_dir else 1, e.name.lower())

    def _rebuild_filtered(self) -> None:
        flt = self._filter
        has_glob = any(ch in flt for ch in "*?[")
        filtered: list[FileEntry] = []
        for e in self._all_entries:
            if not self.show_hidden and e.hidden:
                continue
            if flt:
                low = e.name.lower()
                if has_glob:
                    if not fnmatch.fnmatch(low, flt):
                        continue
                elif flt not in low:
                    continue
            filtered.append(e)

        reverse = self._sort_order == Qt.SortOrder.DescendingOrder
        dirs = [e for e in filtered if e.is_dir]
        files = [e for e in filtered if not e.is_dir]
        dirs.sort(key=self._sort_key, reverse=reverse)
        files.sort(key=self._sort_key, reverse=reverse)
        ordered = [*dirs, *files]

        self.beginResetModel()
        self._entries = ordered
        self._row_by_path = {e.path: i for i, e in enumerate(ordered)}
        self.endResetModel()

    def sort(self, column: int, order: Qt.SortOrder = Qt.SortOrder.AscendingOrder) -> None:  # noqa: N802
        self._sort_col = column
        self._sort_order = order
        self._rebuild_filtered()

    # ------------------------------------------------------------------ QAbstractTableModel API
    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        if parent.isValid():
            return 0
        return len(self._entries)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        if parent.isValid():
            return 0
        return len(COLUMNS)

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole):  # noqa: N802
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            if 0 <= section < len(COLUMNS):
                return COLUMNS[section]
        return None

    def entry(self, index: QModelIndex) -> FileEntry | None:
        if not index.isValid():
            return None
        row = index.row()
        if 0 <= row < len(self._entries):
            return self._entries[row]
        return None

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole):
        e = self.entry(index)
        if e is None:
            return None
        col = index.column()
        if role == ROLE_PATH:
            return e.path
        if role == ROLE_IS_DIR:
            return e.is_dir
        if role == ROLE_GIT_BADGE:
            return e.git_badge
        if role == ROLE_HEAT:
            return e.heat
        if role == ROLE_ARCHIVE_ENTRY:
            return e.archive_entry
        if role == Qt.ItemDataRole.DisplayRole:
            if col == 0:
                return e.name
            if col == 1:
                if e.is_dir:
                    return _human_size(e.dir_bytes) if e.dir_bytes else ""
                return _human_size(e.size)
            if col == 2:
                return _fast_type_label(e)
            if col == 3:
                return _dt.datetime.fromtimestamp(e.mtime).strftime("%Y-%m-%d %H:%M") if e.mtime else ""
        if role == Qt.ItemDataRole.EditRole and col == 0:
            return e.name
        if role == Qt.ItemDataRole.DecorationRole and col == 0:
            if (self.show_thumbnails and self.icon_size >= 48 and not e.is_dir
                    and self.thumbs is not None and not e.path.startswith(archives.ARCHIVE_URI_PREFIX)):
                pm = self.thumbs.get(e.path, e.mtime, e.size)
                if pm is not None:
                    return QIcon(pm)
            return _fast_icon(e)
        if role == Qt.ItemDataRole.ToolTipRole:
            extra = f"\nFolder usage: {_human_size(e.dir_bytes)}" if e.is_dir and e.dir_bytes else ""
            git_tip = f"\nGit status: {e.git_badge}" if e.git_badge else ""
            return f"{e.path}{extra}{git_tip}"
        if role == Qt.ItemDataRole.TextAlignmentRole and col == 1:
            return int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        return None

    def flags(self, index: QModelIndex):
        if not index.isValid():
            return Qt.ItemFlag.NoItemFlags
        f = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsDragEnabled
        if index.column() == 0:
            e = self.entry(index)
            if e is not None and not e.path.startswith(archives.ARCHIVE_URI_PREFIX):
                f |= Qt.ItemFlag.ItemIsEditable
                if e.is_dir:
                    f |= Qt.ItemFlag.ItemIsDropEnabled
        return f

    def setData(self, index: QModelIndex, value, role: int = Qt.ItemDataRole.EditRole) -> bool:  # noqa: N802
        if role == Qt.ItemDataRole.EditRole and index.column() == 0:
            new = str(value).strip()
            path = self.path(index)
            if path and new and new != os.path.basename(path):
                self.rename_requested.emit(path, new)
            return False
        return super().setData(index, value, role)

    # ------------------------------------------------------------------ helpers
    def path(self, index: QModelIndex) -> str:
        e = self.entry(index)
        return e.path if e is not None else ""

    def index_for(self, path: str) -> QModelIndex:
        row = self._row_by_path.get(path)
        if row is not None and 0 <= row < len(self._entries):
            return self.index(row, 0)
        return QModelIndex()

    def is_dir(self, index: QModelIndex) -> bool:
        e = self.entry(index)
        return bool(e and e.is_dir)

    def is_archive_entry(self, index: QModelIndex) -> bool:
        e = self.entry(index)
        return bool(e and e.archive_entry is not None)

    def stats(self) -> tuple[int, int, int]:
        """Return (dirs, files, total_bytes) for visible entries."""
        dirs = files = total = 0
        for e in self._entries:
            if e.is_dir:
                dirs += 1
            else:
                files += 1
                total += e.size
        return dirs, files, total


# =========================================================================== delegate


class AetherItemDelegate(QStyledItemDelegate):
    """Renders folder disk-usage heat-bars, inline Git badges, and smart rename selection."""

    def __init__(self, parent=None, theme: str | dict = "sculk"):
        super().__init__(parent)
        self.theme = theme

    def setEditorData(self, editor, index) -> None:  # noqa: N802
        super().setEditorData(editor, index)
        if isinstance(editor, QLineEdit):
            name = editor.text()
            stem = name
            for compound in (".tar.gz", ".tar.xz", ".tar.bz2", ".tar.zst"):
                if name.lower().endswith(compound):
                    stem = name[: -len(compound)]
                    break
            else:
                if "." in name[1:]:
                    stem = name[: name.rfind(".")]
            editor.setSelection(0, len(stem))

    def paint(self, painter: QPainter, option, index) -> None:
        heat = index.data(ROLE_HEAT)
        is_dir = bool(index.data(ROLE_IS_DIR))
        badge = index.data(ROLE_GIT_BADGE) if index.column() == 0 else ""
        c = colors(self.theme)

        if is_dir and isinstance(heat, (int, float)) and heat > 0 and index.column() == 0:
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            r = option.rect.adjusted(2, 2, -2, -2)
            bar_h = 3
            bar_rect = QRect(r.left() + 4, r.bottom() - bar_h, max(4, int((r.width() - 8) * min(1.0, heat))), bar_h)
            fill = QColor(c["gold"] if heat > 0.75 else c["accent"])
            fill.setAlpha(115)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(fill)
            painter.drawRoundedRect(bar_rect, 1.5, 1.5)
            painter.restore()

        super().paint(painter, option, index)

        if badge:
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            badge_color = {
                "M": c["gold"],
                "A": c["ok"],
                "U": c["error"],
                "D": c["error"],
                "R": c["glow"],
                "?": c["accent"],
            }.get(badge, c["muted"])
            col = QColor(badge_color)
            bg = QColor(badge_color)
            bg.setAlpha(42)
            rect = option.rect
            pill = QRect(rect.right() - 22, rect.top() + max(2, (rect.height() - 16) // 2), 18, 16)
            if pill.left() > rect.left() + 24:
                painter.setPen(col)
                painter.setBrush(bg)
                painter.drawRoundedRect(pill, 4, 4)
                f = QFont(option.font)
                f.setPointSizeF(max(7.5, f.pointSizeF() * 0.78))
                f.setBold(True)
                painter.setFont(f)
                painter.drawText(pill, Qt.AlignmentFlag.AlignCenter, str(badge))
            painter.restore()
