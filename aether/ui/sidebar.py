"""Left sidebar: Places, Bookmarks, Devices (partitions, USB drives, network) and Trash."""

from __future__ import annotations

import os
import shutil

from PyQt6.QtCore import QRect, QSize, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QPainter, QPen
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QFrame,
    QGridLayout,
    QPushButton,
    QStyle,
    QStyledItemDelegate,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from aether import trash
from aether.devices import Device
from aether.ui.icons import icon
from aether.ui.pane import TRASH
from aether.ui.theme import colors

ROLE_KIND = Qt.ItemDataRole.UserRole          # "place" | "bookmark" | "device" | "trash" | "clipboard" | "header"
ROLE_TARGET = Qt.ItemDataRole.UserRole + 1    # path / Device
ROLE_USAGE = Qt.ItemDataRole.UserRole + 2     # fraction used (0..1) or -1


def user_dirs() -> list[tuple[str, str, str]]:
    """XDG user directories that exist, in the conventional order: (label, path, icon)."""
    home = os.path.expanduser("~")
    found: dict[str, str] = {}
    cfg = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config"), "user-dirs.dirs")
    try:
        with open(cfg, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line.startswith("XDG_") and "=" in line:
                    key, val = line.split("=", 1)
                    val = val.strip().strip('"').replace("$HOME", home)
                    found[key[4:-4]] = val  # XDG_DESKTOP_DIR -> DESKTOP
    except OSError:
        pass
    spec = [("DESKTOP", "Desktop", "user-desktop"), ("DOCUMENTS", "Documents", "folder-documents"),
            ("DOWNLOAD", "Downloads", "folder-download"), ("MUSIC", "Music", "folder-music"),
            ("PICTURES", "Pictures", "folder-pictures"), ("VIDEOS", "Videos", "folder-videos")]
    out = [("Home", home, "user-home")]
    for key, default, ic in spec:
        path = found.get(key, os.path.join(home, default))
        if path != home and os.path.isdir(path):
            out.append((os.path.basename(path.rstrip(os.sep)) or default, path, ic))
    return out


class _Delegate(QStyledItemDelegate):
    """Draws the usage bar under mounted devices and an eject button on ejectable ones."""

    def __init__(self, sidebar: "Sidebar"):
        super().__init__(sidebar)
        self.sidebar = sidebar

    def sizeHint(self, option, index) -> QSize:  # noqa: N802
        s = super().sizeHint(option, index)
        return QSize(s.width(), max(s.height(), 26) + (4 if index.data(ROLE_KIND) == "device" else 0))

    def paint(self, painter: QPainter, option, index) -> None:
        kind = index.data(ROLE_KIND)
        if kind == "header":
            painter.save()
            f = option.font
            f.setPointSizeF(max(7.0, f.pointSizeF() * 0.85))
            f.setBold(True)
            f.setCapitalization(f.Capitalization.AllUppercase)
            f.setLetterSpacing(f.SpacingType.PercentageSpacing, 108)
            painter.setFont(f)
            painter.setPen(QColor(colors(self.sidebar.theme)["faint"]))
            painter.drawText(option.rect.adjusted(6, 0, 0, 0),
                             Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, index.data())
            painter.restore()
            return
        super().paint(painter, option, index)
        if kind != "device":
            return
        dev: Device = index.data(ROLE_TARGET)
        c = colors(self.sidebar.theme)
        frac = index.data(ROLE_USAGE)
        rect = option.rect
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if frac is not None and frac >= 0:
            left = rect.left() + 34
            bar = QRect(left, rect.bottom() - 5, max(10, rect.width() - (left - rect.left()) - 34), 3)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(c["border"]))
            painter.drawRoundedRect(bar, 1.5, 1.5)
            fill = QRect(bar)
            fill.setWidth(int(bar.width() * min(1.0, frac)))
            painter.setBrush(QColor(c["error"] if frac > 0.92 else c["accent"]))
            painter.drawRoundedRect(fill, 1.5, 1.5)
        if dev is not None and dev.mounted and (dev.ejectable or dev.kind == "network" or dev.encrypted):
            er = self.eject_rect(rect)
            hover = option.state & QStyle.StateFlag.State_MouseOver
            ic = icon("media-eject")
            if not ic.isNull():
                ic.paint(painter, er, Qt.AlignmentFlag.AlignCenter)
            else:
                painter.setPen(QPen(QColor(c["muted"]), 1.5))
                painter.drawText(er, Qt.AlignmentFlag.AlignCenter, "⏏")
            if hover:
                painter.setPen(QPen(QColor(c["border"]), 1))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRoundedRect(er.adjusted(-3, -3, 3, 3), 4, 4)
        painter.restore()

    @staticmethod
    def eject_rect(rect: QRect) -> QRect:
        size = 16
        return QRect(rect.right() - size - 8, rect.top() + (rect.height() - size) // 2 - 1, size, size)


class Sidebar(QTreeWidget):
    navigate = pyqtSignal(str)
    navigate_new_tab = pyqtSignal(str)
    open_device = pyqtSignal(object)          # Device (mount first if needed, then navigate)
    eject_device = pyqtSignal(object)
    device_menu = pyqtSignal(object, object)  # Device, global pos
    bookmark_menu = pyqtSignal(str, object)   # path, global pos
    trash_menu = pyqtSignal(object)
    show_clipboard = pyqtSignal()
    bookmarks_reordered = pyqtSignal(list)
    drop_on_place = pyqtSignal(list, str)     # paths, target folder

    def __init__(self, cfg, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self.theme = cfg.theme
        self.setObjectName("Sidebar")
        self.setHeaderHidden(True)
        self.setRootIsDecorated(False)
        self.setIndentation(4)
        self.setIconSize(QSize(18, 18))
        self.setMouseTracking(True)
        self.setUniformRowHeights(False)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setAcceptDrops(True)
        self.setDragEnabled(True)
        self.setDragDropMode(QAbstractItemView.DragDropMode.DragDrop)
        self.setMinimumWidth(180)
        self.delegate = _Delegate(self)
        self.setItemDelegate(self.delegate)
        self.customContextMenuRequested.connect(self._context)
        self.itemClicked.connect(self._clicked)
        self.devices: list[Device] = []
        self.network: list[Device] = []
        self.clipboard_enabled = True
        self._press_pos = None
        self.rebuild()

    # ------------------------------------------------------------------ building
    def _header(self, text: str) -> QTreeWidgetItem:
        it = QTreeWidgetItem([text])
        it.setData(0, ROLE_KIND, "header")
        it.setFlags(Qt.ItemFlag.ItemIsEnabled)
        it.setSizeHint(0, QSize(0, 28))
        self.addTopLevelItem(it)
        return it

    def _item(self, label: str, kind: str, target, ic: str, tip: str = "") -> QTreeWidgetItem:
        it = QTreeWidgetItem([label])
        it.setIcon(0, icon(ic) if not icon(ic).isNull() else icon("folder"))
        it.setData(0, ROLE_KIND, kind)
        it.setData(0, ROLE_TARGET, target)
        it.setToolTip(0, tip or (target if isinstance(target, str) else ""))
        flags = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
        if kind in ("place", "bookmark", "device", "trash"):
            flags |= Qt.ItemFlag.ItemIsDropEnabled
        if kind == "bookmark":
            flags |= Qt.ItemFlag.ItemIsDragEnabled
        it.setFlags(flags)
        self.addTopLevelItem(it)
        return it

    def rebuild(self) -> None:
        current = self.current_target()
        self.clear()
        self._header("Places")
        for label, path, ic in user_dirs():
            self._item(label, "place", path, ic)
        n = trash.count()
        t = self._item("Trash", "trash", TRASH, "user-trash-full" if n else "user-trash",
                       f"{n} item{'s' if n != 1 else ''} in the trash")
        t.setData(0, ROLE_USAGE, None)
        if self.cfg.bookmarks:
            self._header("Bookmarks")
            for path in self.cfg.bookmarks:
                exists = os.path.isdir(path)
                it = self._item(os.path.basename(path.rstrip(os.sep)) or path, "bookmark", path,
                                "folder-bookmark" if exists else "folder-important")
                if not exists:
                    it.setToolTip(0, f"{path}\n(not available — maybe on a drive that is not mounted)")
                    it.setForeground(0, QColor(colors(self.theme)["faint"]))
        self._header("Devices")
        self._item("File System", "place", "/", "drive-harddisk-root" if not icon("drive-harddisk-root").isNull()
                   else "drive-harddisk", "The root of this computer ( / )")
        for dev in self.devices:
            if dev.mountpoint == "/":
                continue
            self._device_item(dev)
        if self.network:
            self._header("Network")
            for dev in self.network:
                self._device_item(dev)
        if self.clipboard_enabled:
            self._header("Tools")
            self._item("Clipboard History", "clipboard", None, "edit-paste", "Everything you copied, searchable")
        if current:
            self.select_target(current)

    def _device_item(self, dev: Device) -> None:
        it = self._item(dev.display_name, "device", dev, dev.icon_name, dev.description)
        frac = -1.0
        if dev.mountpoint:
            try:
                du = shutil.disk_usage(dev.mountpoint)
                frac = du.used / du.total if du.total else -1.0
                it.setToolTip(0, f"{dev.description}\n{_size(du.free)} free of {_size(du.total)}")
            except OSError:
                pass
        else:
            it.setForeground(0, QColor(colors(self.theme)["muted"]))
            hint = "locked — click to unlock" if dev.locked else "not mounted — click to mount"
            it.setToolTip(0, f"{dev.description}\n{hint}")
        it.setData(0, ROLE_USAGE, frac)

    def set_devices(self, devices: list[Device]) -> None:
        self.devices = [d for d in devices if d.kind != "network"]
        self.network = [d for d in devices if d.kind == "network"]
        self.rebuild()

    # ------------------------------------------------------------------ selection sync
    def current_target(self) -> str:
        it = self.currentItem()
        if not it:
            return ""
        t = it.data(0, ROLE_TARGET)
        if isinstance(t, Device):
            return t.mountpoint or ""
        return t or ""

    def select_target(self, location: str) -> None:
        """Highlight the place that best matches ``location`` (longest prefix wins)."""
        best, best_len = None, -1
        for i in range(self.topLevelItemCount()):
            it = self.topLevelItem(i)
            t = it.data(0, ROLE_TARGET)
            path = t.mountpoint if isinstance(t, Device) else t
            if not isinstance(path, str) or not path:
                continue
            if location == path or (path != "/" and location.startswith(path.rstrip(os.sep) + os.sep)):
                # exact match beats prefix; Home only wins on exact match unless nothing else fits
                score = len(path) + (10_000 if location == path else 0)
                if score > best_len:
                    best, best_len = it, score
        self.blockSignals(True)
        self.setCurrentItem(best) if best else self.clearSelection()
        self.blockSignals(False)

    # ------------------------------------------------------------------ interaction
    def _clicked(self, it: QTreeWidgetItem, _col: int) -> None:
        kind = it.data(0, ROLE_KIND)
        target = it.data(0, ROLE_TARGET)
        if kind == "device":
            pos = self._press_pos
            rect = self.visualItemRect(it)
            hit = self.delegate.eject_rect(rect).adjusted(-4, -4, 4, 4)
            if pos is not None and target.mounted and hit.contains(pos):
                self.eject_device.emit(target)
            else:
                self.open_device.emit(target)
        elif kind == "clipboard":
            self.show_clipboard.emit()
        elif kind in ("place", "bookmark", "trash") and target:
            self.navigate.emit(target)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        self._press_pos = event.position().toPoint()
        if event.button() == Qt.MouseButton.MiddleButton:
            it = self.itemAt(event.position().toPoint())
            if it:
                t = it.data(0, ROLE_TARGET)
                path = t.mountpoint if isinstance(t, Device) else t
                if isinstance(path, str) and path and path != TRASH:
                    self.navigate_new_tab.emit(path)
            return
        super().mousePressEvent(event)

    def _context(self, pos) -> None:
        it = self.itemAt(pos)
        if not it:
            return
        kind = it.data(0, ROLE_KIND)
        gpos = self.viewport().mapToGlobal(pos)
        if kind == "device":
            self.device_menu.emit(it.data(0, ROLE_TARGET), gpos)
        elif kind in ("bookmark", "place"):
            self.bookmark_menu.emit(it.data(0, ROLE_TARGET), gpos)
        elif kind == "trash":
            self.trash_menu.emit(gpos)

    # ------------------------------------------------------------------ drag & drop
    def dragEnterEvent(self, event) -> None:  # noqa: N802
        if event.mimeData().hasUrls() or event.source() is self:
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event) -> None:  # noqa: N802
        if event.source() is self:
            super().dragMoveEvent(event)
            return
        it = self.itemAt(event.position().toPoint())
        if it and it.data(0, ROLE_KIND) in ("place", "bookmark", "trash", "device"):
            event.acceptProposedAction()
        elif it is None or it.data(0, ROLE_KIND) == "header":
            event.acceptProposedAction()  # drop on empty space / header = add bookmark
        else:
            event.ignore()

    def dropEvent(self, event) -> None:  # noqa: N802
        if event.source() is self:
            # reordering bookmarks
            super().dropEvent(event)
            order = []
            for i in range(self.topLevelItemCount()):
                it = self.topLevelItem(i)
                if it.data(0, ROLE_KIND) == "bookmark":
                    order.append(it.data(0, ROLE_TARGET))
            self.bookmarks_reordered.emit(order)
            return
        paths = [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()]
        if not paths:
            return
        it = self.itemAt(event.position().toPoint())
        kind = it.data(0, ROLE_KIND) if it else None
        target = it.data(0, ROLE_TARGET) if it else None
        if kind in (None, "header"):
            dirs = [p for p in paths if os.path.isdir(p)]
            if dirs:
                self.bookmarks_reordered.emit(list(dict.fromkeys([*self.cfg.bookmarks, *dirs])))
        elif kind == "device":
            if target.mountpoint:
                self.drop_on_place.emit(paths, target.mountpoint)
        elif target:
            self.drop_on_place.emit(paths, target)
        event.acceptProposedAction()


def _size(n: int) -> str:
    from aether.ui.pane import human_size
    return human_size(n)


class SidebarPanel(QFrame):
    """Left sidebar container: workspace filter tabs + Places/Bookmarks/Devices tree."""

    mode_selected = pyqtSignal(str)  # files | all | code | notes | clipboard | actions

    TABS = (
        ("files", "Files"),
        ("all", "All Semantic"),
        ("code", "Code"),
        ("notes", "Notes & PDFs"),
        ("clipboard", "Clipboard History"),
        ("actions", "Actions"),
    )

    def __init__(self, cfg, parent=None):
        super().__init__(parent)
        self.setObjectName("SidebarContainer")
        self.setMinimumWidth(200)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(6, 6, 6, 6)
        lay.setSpacing(6)

        tabs_card = QFrame()
        tabs_card.setObjectName("SidebarTabs")
        grid = QGridLayout(tabs_card)
        grid.setContentsMargins(4, 4, 4, 4)
        grid.setSpacing(4)
        self._group = QButtonGroup(self)
        self._buttons: dict[str, QPushButton] = {}
        for idx, (key, label) in enumerate(self.TABS):
            btn = QPushButton(label)
            btn.setObjectName("SidebarTabBtn")
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self._group.addButton(btn)
            self._buttons[key] = btn
            btn.clicked.connect(lambda _=False, k=key: self.mode_selected.emit(k))
            grid.addWidget(btn, idx // 2, idx % 2)
        self._buttons["files"].setChecked(True)
        lay.addWidget(tabs_card)

        self.tree = Sidebar(cfg, self)
        lay.addWidget(self.tree, 1)

        # Forward Sidebar signals & attributes cleanly
        self.navigate = self.tree.navigate
        self.navigate_new_tab = self.tree.navigate_new_tab
        self.open_device = self.tree.open_device
        self.eject_device = self.tree.eject_device
        self.device_menu = self.tree.device_menu
        self.bookmark_menu = self.tree.bookmark_menu
        self.trash_menu = self.tree.trash_menu
        self.show_clipboard = self.tree.show_clipboard
        self.bookmarks_reordered = self.tree.bookmarks_reordered
        self.drop_on_place = self.tree.drop_on_place

    def set_active_mode(self, mode: str) -> None:
        if mode in self._buttons:
            self._buttons[mode].setChecked(True)

    @property
    def theme(self):
        return self.tree.theme

    @theme.setter
    def theme(self, value) -> None:
        self.tree.theme = value
        self.tree.viewport().update()

    @property
    def clipboard_enabled(self) -> bool:
        return self.tree.clipboard_enabled

    @clipboard_enabled.setter
    def clipboard_enabled(self, val: bool) -> None:
        self.tree.clipboard_enabled = val

    def rebuild(self) -> None:
        self.tree.rebuild()

    def set_devices(self, devices: list[Device]) -> None:
        self.tree.set_devices(devices)

    def select_target(self, location: str) -> None:
        self.tree.select_target(location)
