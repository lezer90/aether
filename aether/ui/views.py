"""File model, thumbnails and the three file views (icons, compact, details)."""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
import subprocess
import tempfile
from collections import OrderedDict
from urllib.parse import quote

from PyQt6.QtCore import QObject, QRunnable, QSize, Qt, QThreadPool, pyqtSignal
from PyQt6.QtGui import QAction, QIcon, QImage, QImageReader, QPixmap
from PyQt6.QtWidgets import QAbstractItemView, QHeaderView, QListView, QMenu, QTreeView

from aether.ui.async_model import AetherItemDelegate, AsyncFileModel

log = logging.getLogger(__name__)

IMAGE_EXT = {"png", "jpg", "jpeg", "gif", "bmp", "webp", "tif", "tiff", "ico", "svg", "avif", "heic", "jxl", "xpm"}
VIDEO_EXT = {"mp4", "mkv", "webm", "avi", "mov", "m4v", "wmv", "flv", "mpg", "mpeg", "3gp"}
DOC_EXT = {"pdf"}


# =============================================================================== thumbnails


def _thumb_cache_path(path: str, mtime: int) -> tuple[str, str]:
    uri = "file://" + quote(os.path.abspath(path))
    base = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    name = hashlib.md5(uri.encode()).hexdigest() + ".png"
    return os.path.join(base, "thumbnails", "large", name), uri


class _ThumbSignals(QObject):
    done = pyqtSignal(str, QImage)


class _ThumbTask(QRunnable):
    """Loads a thumbnail from the freedesktop cache or generates (and caches) it."""

    def __init__(self, path: str, signals: _ThumbSignals):
        super().__init__()
        self.path, self.signals = path, signals

    def run(self) -> None:
        img = QImage()
        try:
            st = os.stat(self.path)
            cache, uri = _thumb_cache_path(self.path, int(st.st_mtime))
            if os.path.exists(cache):
                cached = QImage(cache)
                if not cached.isNull() and cached.text("Thumb::MTime") == str(int(st.st_mtime)):
                    img = cached
            if img.isNull():
                img = self._generate()
                if not img.isNull():
                    img.setText("Thumb::URI", uri)
                    img.setText("Thumb::MTime", str(int(st.st_mtime)))
                    img.setText("Software", "Aether")
                    os.makedirs(os.path.dirname(cache), mode=0o700, exist_ok=True)
                    tmp = cache + f".{os.getpid()}.tmp"
                    if img.save(tmp, "PNG"):
                        os.replace(tmp, cache)
        except OSError:
            img = QImage()
        except Exception:  # noqa: BLE001 - a broken image must never crash the app
            log.debug("thumbnail failed for %s", self.path, exc_info=True)
            img = QImage()
        self.signals.done.emit(self.path, img)

    def _generate(self) -> QImage:
        ext = self.path.rsplit(".", 1)[-1].lower() if "." in self.path else ""
        if ext in VIDEO_EXT or ext in DOC_EXT:
            return self._external(ext)
        reader = QImageReader(self.path)
        reader.setAutoTransform(True)
        size = reader.size()
        if size.isValid() and (size.width() > 256 or size.height() > 256):
            reader.setScaledSize(size.scaled(256, 256, Qt.AspectRatioMode.KeepAspectRatio))
        img = reader.read()
        return img

    def _external(self, ext: str) -> QImage:
        with tempfile.TemporaryDirectory(prefix="aether-thumb-") as tmp:
            out = os.path.join(tmp, "t.png")
            if ext in VIDEO_EXT and shutil.which("ffmpegthumbnailer"):
                argv = ["ffmpegthumbnailer", "-i", self.path, "-o", out, "-s", "256", "-c", "png"]
            elif ext == "pdf" and shutil.which("pdftoppm"):
                argv = ["pdftoppm", "-png", "-singlefile", "-scale-to", "256", "-f", "1", "-l", "1", self.path,
                        out[:-4]]
            else:
                return QImage()
            try:
                subprocess.run(argv, capture_output=True, timeout=15)
            except (OSError, subprocess.SubprocessError):
                return QImage()
            return QImage(out) if os.path.exists(out) else QImage()


class ThumbnailManager(QObject):
    ready = pyqtSignal(str)

    def __init__(self, max_mb: float = 30.0, parent=None):
        super().__init__(parent)
        self.enabled = True
        self.max_bytes = int(max_mb * 1024 * 1024)
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(max(2, min(4, QThreadPool.globalInstance().maxThreadCount() // 2)))
        self.cache: OrderedDict[str, QPixmap] = OrderedDict()
        self.failed: set[str] = set()
        self.pending: set[str] = set()
        self.signals = _ThumbSignals()
        self.signals.done.connect(self._on_done)
        self.has_ffmpeg = bool(shutil.which("ffmpegthumbnailer"))
        self.has_pdftoppm = bool(shutil.which("pdftoppm"))

    def supported(self, path: str, size: int) -> bool:
        ext = path.rsplit(".", 1)[-1].lower() if "." in path else ""
        if ext in IMAGE_EXT:
            ok = True
        elif ext in VIDEO_EXT:
            ok = self.has_ffmpeg
        elif ext in DOC_EXT:
            ok = self.has_pdftoppm
        else:
            return False
        return ok and (ext in VIDEO_EXT or size <= self.max_bytes)

    def get(self, path: str, mtime: float, size: int) -> QPixmap | None:
        key = f"{path}\0{int(mtime)}"
        pm = self.cache.get(key)
        if pm is not None:
            self.cache.move_to_end(key)
            return pm
        if not self.enabled or key in self.failed or key in self.pending or not self.supported(path, size):
            return None
        self.pending.add(key)
        self.pool.start(_ThumbTask(path, self.signals))
        return None

    def _on_done(self, path: str, img: QImage) -> None:
        try:
            mtime = int(os.stat(path).st_mtime)
        except OSError:
            mtime = 0
        key = f"{path}\0{mtime}"
        self.pending = {k for k in self.pending if not k.startswith(path + "\0")}
        if img.isNull():
            self.failed.add(key)
            return
        self.cache[key] = QPixmap.fromImage(img)
        while len(self.cache) > 1500:
            self.cache.popitem(last=False)
        self.ready.emit(path)

    def clear(self) -> None:
        self.cache.clear()
        self.failed.clear()


# =============================================================================== model


FileModel = AsyncFileModel


# =============================================================================== views


RenameDelegate = AetherItemDelegate


class DropMixin:
    """Shared drag & drop: dropping files asks Move / Copy / Link (Ctrl = copy, Shift = move, Ctrl+Shift = link)."""

    drop_requested = None  # set per class as pyqtSignal(list, str, str)

    def _setup_dnd(self) -> None:
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.setDropIndicatorShown(True)
        self.setDragDropMode(QAbstractItemView.DragDropMode.DragDrop)
        self.setDefaultDropAction(Qt.DropAction.CopyAction)
        self.cwd = ""

    def dragEnterEvent(self, event) -> None:  # noqa: N802
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event) -> None:  # noqa: N802
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event) -> None:  # noqa: N802
        md = event.mimeData()
        paths = [u.toLocalFile() for u in md.urls() if u.isLocalFile()]
        if not paths:
            event.ignore()
            return
        index = self.indexAt(event.position().toPoint())
        model = self.model()
        target = self.cwd
        if index.isValid() and model.is_dir(index):
            target = model.path(index)
        if not target or any(os.path.abspath(p) == os.path.abspath(target) for p in paths):
            event.ignore()
            return
        mods = event.modifiers()
        ctrl = bool(mods & Qt.KeyboardModifier.ControlModifier)
        shift = bool(mods & Qt.KeyboardModifier.ShiftModifier)
        if ctrl and shift:
            action = "link"
        elif ctrl:
            action = "copy"
        elif shift:
            action = "move"
        else:
            menu = QMenu(self)
            acts = {menu.addAction(QIcon.fromTheme("go-jump"), "Move Here\tShift"): "move",
                    menu.addAction(QIcon.fromTheme("edit-copy"), "Copy Here\tCtrl"): "copy",
                    menu.addAction(QIcon.fromTheme("insert-link"), "Link Here\tCtrl+Shift"): "link"}
            menu.addSeparator()
            menu.addAction(QIcon.fromTheme("process-stop"), "Cancel\tEsc")
            chosen = menu.exec(self.viewport().mapToGlobal(event.position().toPoint()))
            action = acts.get(chosen) if isinstance(chosen, QAction) else None
        # report Copy back to the source so Qt never tries to delete rows after a "move"
        event.setDropAction(Qt.DropAction.CopyAction)
        event.accept()
        if action:
            self.drop_requested.emit(paths, target, action)


def _common_setup(view: QAbstractItemView) -> None:
    view.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
    view.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    view.setEditTriggers(QAbstractItemView.EditTrigger.EditKeyPressed |
                         QAbstractItemView.EditTrigger.SelectedClicked)
    view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
    view.setItemDelegate(AetherItemDelegate(view))
    view.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
    view.setTextElideMode(Qt.TextElideMode.ElideMiddle)


class IconView(DropMixin, QListView):
    drop_requested = pyqtSignal(list, str, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        _common_setup(self)
        self._setup_dnd()
        self.setViewMode(QListView.ViewMode.IconMode)
        self.setMovement(QListView.Movement.Static)
        self.setResizeMode(QListView.ResizeMode.Adjust)
        self.setFlow(QListView.Flow.LeftToRight)
        self.setWrapping(True)
        self.setWordWrap(True)
        self.setUniformItemSizes(True)
        self.setSelectionRectVisible(True)
        self.setSpacing(4)
        self.set_icon_size(64)

    def set_icon_size(self, size: int) -> None:
        self.setIconSize(QSize(size, size))
        width = max(96, size + 44)
        self.setGridSize(QSize(width, size + 46))


class CompactView(DropMixin, QListView):
    drop_requested = pyqtSignal(list, str, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        _common_setup(self)
        self._setup_dnd()
        self.setViewMode(QListView.ViewMode.ListMode)
        self.setFlow(QListView.Flow.TopToBottom)
        self.setWrapping(True)
        self.setResizeMode(QListView.ResizeMode.Adjust)
        self.setUniformItemSizes(True)
        self.setSelectionRectVisible(True)
        self.setSpacing(1)
        self.set_icon_size(22)

    def set_icon_size(self, size: int) -> None:
        size = max(16, min(48, size // 2))
        self.setIconSize(QSize(size, size))
        self.setGridSize(QSize(max(180, size * 9), size + 8))


class DetailsView(DropMixin, QTreeView):
    drop_requested = pyqtSignal(list, str, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        _common_setup(self)
        self._setup_dnd()
        self.setRootIsDecorated(False)
        self.setItemsExpandable(False)
        self.setUniformRowHeights(True)
        self.setSortingEnabled(True)
        self.setAllColumnsShowFocus(True)
        self.setAlternatingRowColors(True)
        self.sortByColumn(0, Qt.SortOrder.AscendingOrder)
        header = self.header()
        header.setStretchLastSection(False)
        header.setSectionsMovable(True)
        self.set_icon_size(22)

    def setModel(self, model) -> None:  # noqa: N802
        super().setModel(model)
        header = self.header()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col, width in ((1, 90), (2, 140), (3, 150)):
            header.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
            header.resizeSection(col, width)

    def set_icon_size(self, size: int) -> None:
        size = max(16, min(48, size // 3 + 6))
        self.setIconSize(QSize(size, size))
