"""Interactive QGraphicsView 2D spatial moodboard canvas with .aether_canvas.json persistence."""

from __future__ import annotations

import json
import math
import os
import uuid

from PyQt6.QtCore import QMimeDatabase, QPointF, QRectF, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QPainter,
    QPainterPath,
    QPen,
    QPolygonF,
    QWheelEvent,
)
from PyQt6.QtWidgets import (
    QFrame,
    QGraphicsItem,
    QGraphicsPathItem,
    QGraphicsScene,
    QGraphicsView,
    QHBoxLayout,
    QInputDialog,
    QMenu,
    QPushButton,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from aether.ui.icons import icon
from aether.ui.theme import colors

_MIME = QMimeDatabase()

SIDECAR = ".aether_canvas.json"

NOTE_ACCENTS = {
    "cyan": ("#10323c", "#00bcd4", "#80d8ff"),
    "gold": ("#342910", "#ffca28", "#ffe082"),
    "emerald": ("#103526", "#4cc38a", "#a5e8c6"),
    "rose": ("#381721", "#ef6b73", "#ff9ea4"),
}


class CanvasEdgeItem(QGraphicsPathItem):
    """Curved directional connector arrow between two canvas nodes."""

    def __init__(self, src_id: str, dst_id: str, src_item: QGraphicsItem, dst_item: QGraphicsItem,
                 theme: str | dict = "sculk"):
        super().__init__()
        self.src_id = src_id
        self.dst_id = dst_id
        self.src_item = src_item
        self.dst_item = dst_item
        self.theme = theme
        self.setZValue(-1)
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsSelectable, True)
        self.update_path()

    def update_path(self) -> None:
        if self.src_item.scene() is None or self.dst_item.scene() is None:
            return
        p1 = self.src_item.sceneBoundingRect().center()
        p2 = self.dst_item.sceneBoundingRect().center()
        dx = p2.x() - p1.x()
        c1 = QPointF(p1.x() + dx * 0.45, p1.y())
        c2 = QPointF(p2.x() - dx * 0.45, p2.y())
        path = QPainterPath(p1)
        path.cubicTo(c1, c2, p2)
        self.setPath(path)

    def paint(self, painter: QPainter, option, widget=None) -> None:
        c = colors(self.theme)
        col = QColor(c["gold"] if self.isSelected() else c["glow"])
        col.setAlpha(210 if self.isSelected() else 160)
        pen = QPen(col, 2.2 if self.isSelected() else 1.6)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(self.path())

        # Draw arrowhead near midpoint for clarity even when endpoints are behind cards
        p = self.path()
        t = 0.55
        pt = p.pointAtPercent(t)
        ang = math.radians(-p.angleAtPercent(t))
        sz = 9.0
        p_a = QPointF(pt.x() - sz * math.cos(ang - math.pi / 6), pt.y() - sz * math.sin(ang - math.pi / 6))
        p_b = QPointF(pt.x() - sz * math.cos(ang + math.pi / 6), pt.y() - sz * math.sin(ang + math.pi / 6))
        painter.setBrush(col)
        painter.drawPolygon(QPolygonF([pt, p_a, p_b]))


class CanvasFileItem(QGraphicsItem):
    """Draggable glassmorphic card representing a file or directory."""

    WIDTH = 148
    HEIGHT = 96

    def __init__(self, path: str, is_dir: bool, canvas_view: "SpatialCanvasView"):
        super().__init__()
        self.node_id = os.path.basename(path)
        self.path = path
        self.is_dir = is_dir
        self.canvas_view = canvas_view
        self.setFlags(
            QGraphicsItem.GraphicsItemFlag.ItemIsMovable
            | QGraphicsItem.GraphicsItemFlag.ItemIsSelectable
            | QGraphicsItem.GraphicsItemFlag.ItemSendsGeometryChanges
        )
        self.setAcceptHoverEvents(True)
        self._hovered = False
        ic = icon("folder") if is_dir else icon(_MIME.mimeTypeForFile(path).iconName())
        if ic.isNull():
            ic = icon("text-x-generic")
        self._pixmap = ic.pixmap(38, 38)
        self.setToolTip(path)

    def boundingRect(self) -> QRectF:
        return QRectF(0, 0, self.WIDTH, self.HEIGHT)

    def paint(self, painter: QPainter, option, widget=None) -> None:
        c = colors(self.canvas_view.theme)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = self.boundingRect().adjusted(1, 1, -1, -1)
        bg = QColor(c["surface"])
        bg.setAlpha(230 if self.isSelected() else (215 if self._hovered else 190))
        border = QColor(c["glow"] if self.isSelected() else (c["accent"] if self._hovered else c["border"]))
        border.setAlpha(240 if self.isSelected() else 140)
        painter.setBrush(QBrush(bg))
        painter.setPen(QPen(border, 1.8 if self.isSelected() else 1.1))
        painter.drawRoundedRect(rect, 10, 10)

        if not self._pixmap.isNull():
            px = (self.WIDTH - self._pixmap.width()) / 2
            painter.drawPixmap(int(px), 12, self._pixmap)

        painter.setPen(QColor(c["text"]))
        f = QFont(painter.font())
        f.setPointSizeF(9.0)
        f.setWeight(QFont.Weight.DemiBold if self.is_dir else QFont.Weight.Normal)
        painter.setFont(f)
        text_rect = QRectF(8, 56, self.WIDTH - 16, 34)
        elided = painter.fontMetrics().elidedText(self.node_id, Qt.TextElideMode.ElideMiddle, int(text_rect.width()))
        painter.drawText(text_rect, Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop, elided)
        painter.restore()

    def hoverEnterEvent(self, event) -> None:
        self._hovered = True
        self.update()
        super().hoverEnterEvent(event)

    def hoverLeaveEvent(self, event) -> None:
        self._hovered = False
        self.update()
        super().hoverLeaveEvent(event)

    def itemChange(self, change, value):
        if change == QGraphicsItem.GraphicsItemChange.ItemPositionHasChanged:
            self.canvas_view.on_node_moved(self)
        return super().itemChange(change, value)


class CanvasNoteItem(QGraphicsItem):
    """Draggable sticky note pinned on the spatial canvas."""

    WIDTH = 180
    HEIGHT = 120

    def __init__(self, note_id: str, text: str, color_key: str, canvas_view: "SpatialCanvasView"):
        super().__init__()
        self.node_id = note_id
        self.text = text
        self.color_key = color_key if color_key in NOTE_ACCENTS else "gold"
        self.canvas_view = canvas_view
        self.setFlags(
            QGraphicsItem.GraphicsItemFlag.ItemIsMovable
            | QGraphicsItem.GraphicsItemFlag.ItemIsSelectable
            | QGraphicsItem.GraphicsItemFlag.ItemSendsGeometryChanges
        )
        self.setAcceptHoverEvents(True)
        self._hovered = False

    def boundingRect(self) -> QRectF:
        return QRectF(0, 0, self.WIDTH, self.HEIGHT)

    def paint(self, painter: QPainter, option, widget=None) -> None:
        bg_hex, br_hex, title_hex = NOTE_ACCENTS[self.color_key]
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = self.boundingRect().adjusted(1, 1, -1, -1)
        bg = QColor(bg_hex)
        bg.setAlpha(232)
        border = QColor(title_hex if self.isSelected() else br_hex)
        painter.setBrush(bg)
        painter.setPen(QPen(border, 2.0 if self.isSelected() else 1.2))
        painter.drawRoundedRect(rect, 10, 10)

        # Header stripe
        painter.setPen(QColor(title_hex))
        hf = QFont(painter.font())
        hf.setPointSizeF(8.0)
        hf.setBold(True)
        painter.setFont(hf)
        painter.drawText(QRectF(10, 6, self.WIDTH - 20, 16), Qt.AlignmentFlag.AlignLeft, "STICKY NOTE")

        painter.setPen(QColor("#e6edf3"))
        bf = QFont(painter.font())
        bf.setPointSizeF(9.0)
        bf.setBold(False)
        painter.setFont(bf)
        painter.drawText(
            QRectF(10, 26, self.WIDTH - 20, self.HEIGHT - 34),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop | Qt.TextFlag.TextWordWrap,
            self.text,
        )
        painter.restore()

    def itemChange(self, change, value):
        if change == QGraphicsItem.GraphicsItemChange.ItemPositionHasChanged:
            self.canvas_view.on_node_moved(self)
        return super().itemChange(change, value)


class _CanvasGraphicsView(QGraphicsView):
    node_clicked = pyqtSignal(object, object)          # item, event
    node_double_clicked = pyqtSignal(object)
    bg_context = pyqtSignal(object, object)            # global_pos, scene_pos
    item_context = pyqtSignal(object, object)          # item, global_pos

    def __init__(self, scene: QGraphicsScene, parent=None):
        super().__init__(scene, parent)
        self.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform)
        self.setDragMode(QGraphicsView.DragMode.RubberBandDrag)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setViewportUpdateMode(QGraphicsView.ViewportUpdateMode.SmartViewportUpdate)
        self.setFrameShape(QFrame.Shape.NoFrame)

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier or True:
            factor = 1.12 if event.angleDelta().y() > 0 else 1 / 1.12
            self.scale(factor, factor)
            event.accept()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        item = self.itemAt(event.position().toPoint())
        if event.button() == Qt.MouseButton.MiddleButton:
            self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        if item is not None and event.button() == Qt.MouseButton.LeftButton:
            self.node_clicked.emit(item, event)
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        super().mouseReleaseEvent(event)
        if event.button() == Qt.MouseButton.MiddleButton:
            self.setDragMode(QGraphicsView.DragMode.RubberBandDrag)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        item = self.itemAt(event.position().toPoint())
        if item is not None:
            self.node_double_clicked.emit(item)
            return
        super().mouseDoubleClickEvent(event)

    def contextMenuEvent(self, event) -> None:  # noqa: N802
        item = self.itemAt(event.pos())
        if item is None:
            self.bg_context.emit(event.globalPos(), self.mapToScene(event.pos()))
        else:
            self.item_context.emit(item, event.globalPos())


class SpatialCanvasView(QWidget):
    """2D directory moodboard with .aether_canvas.json sidecar persistence."""

    open_path = pyqtSignal(str)
    selection_changed = pyqtSignal()
    context_menu = pyqtSignal(object, list, bool)     # global_pos, paths, background

    def __init__(self, theme: str | dict = "sculk", parent=None):
        super().__init__(parent)
        self.theme = theme
        self.cwd = ""
        self.show_hidden = False
        self._nodes: dict[str, QGraphicsItem] = {}
        self._edges: list[CanvasEdgeItem] = []
        self._connect_src: QGraphicsItem | None = None
        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(300)
        self._save_timer.timeout.connect(self.save_layout)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        tb = QFrame()
        tb.setObjectName("CanvasToolbar")
        tl = QHBoxLayout(tb)
        tl.setContentsMargins(8, 4, 8, 4)
        tl.setSpacing(6)

        self.btn_note = QPushButton("+ Sticky Note")
        self.btn_note.clicked.connect(lambda: self.add_note())
        tl.addWidget(self.btn_note)

        self.btn_connect = QToolButton()
        self.btn_connect.setText("Connect Arrows")
        self.btn_connect.setCheckable(True)
        self.btn_connect.toggled.connect(lambda _: setattr(self, "_connect_src", None))
        tl.addWidget(self.btn_connect)

        self.btn_arrange = QPushButton("Auto-Arrange")
        self.btn_arrange.clicked.connect(self.auto_arrange)
        tl.addWidget(self.btn_arrange)

        self.btn_fit = QPushButton("Fit View")
        self.btn_fit.clicked.connect(self.fit_view)
        tl.addWidget(self.btn_fit)

        tl.addStretch(1)
        lay.addWidget(tb)

        self.scene = QGraphicsScene(self)
        self.scene.selectionChanged.connect(self.selection_changed)
        self.view = _CanvasGraphicsView(self.scene, self)
        self.view.node_clicked.connect(self._on_node_clicked)
        self.view.node_double_clicked.connect(self._on_node_double_clicked)
        self.view.bg_context.connect(self._on_bg_context)
        self.view.item_context.connect(self._on_item_context)
        lay.addWidget(self.view, 1)

    def load_directory(self, path: str, show_hidden: bool = False) -> None:
        self.cwd = path if path and os.path.isdir(path) else ""
        self.show_hidden = show_hidden
        self._connect_src = None
        self.scene.clear()
        self._nodes.clear()
        self._edges.clear()
        if not self.cwd:
            return

        data = self._read_sidecar()
        saved_nodes: dict[str, dict] = data.get("nodes", {})
        saved_notes: list[dict] = data.get("notes", [])
        saved_edges: list[dict] = data.get("edges", [])

        try:
            entries = sorted(os.scandir(self.cwd), key=lambda e: (not e.is_dir(), e.name.lower()))
        except OSError:
            entries = []

        col, row = 0, 0
        cols = 5
        for de in entries:
            if de.name == SIDECAR:
                continue
            if not self.show_hidden and de.name.startswith("."):
                continue
            try:
                is_dir = de.is_dir(follow_symlinks=True)
            except OSError:
                is_dir = False
            item = CanvasFileItem(de.path, is_dir, self)
            pos = saved_nodes.get(de.name)
            if pos and "x" in pos and "y" in pos:
                item.setPos(float(pos["x"]), float(pos["y"]))
            else:
                item.setPos(col * 172 + 24, row * 120 + 24)
                col += 1
                if col >= cols:
                    col = 0
                    row += 1
            self.scene.addItem(item)
            self._nodes[item.node_id] = item

        for n in saved_notes:
            nid = n.get("id") or f"note:{uuid.uuid4().hex[:8]}"
            note = CanvasNoteItem(nid, n.get("text", ""), n.get("color", "gold"), self)
            note.setPos(float(n.get("x", 40)), float(n.get("y", 40)))
            self.scene.addItem(note)
            self._nodes[nid] = note

        for ed in saved_edges:
            s_id, d_id = ed.get("from", ""), ed.get("to", "")
            s_it, d_it = self._nodes.get(s_id), self._nodes.get(d_id)
            if s_it is not None and d_it is not None:
                edge = CanvasEdgeItem(s_id, d_id, s_it, d_it, self.theme)
                self.scene.addItem(edge)
                self._edges.append(edge)

        self.scene.setSceneRect(self.scene.itemsBoundingRect().adjusted(-120, -120, 120, 120))

    def _sidecar_path(self) -> str:
        return os.path.join(self.cwd, SIDECAR)

    def _read_sidecar(self) -> dict:
        if not self.cwd:
            return {}
        try:
            with open(self._sidecar_path(), encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def save_layout(self) -> None:
        if not self.cwd or not os.access(self.cwd, os.W_OK):
            return
        nodes = {}
        notes = []
        for nid, item in self._nodes.items():
            p = item.pos()
            if isinstance(item, CanvasFileItem):
                nodes[nid] = {"x": round(p.x(), 1), "y": round(p.y(), 1)}
            elif isinstance(item, CanvasNoteItem):
                notes.append({
                    "id": nid,
                    "x": round(p.x(), 1),
                    "y": round(p.y(), 1),
                    "text": item.text,
                    "color": item.color_key,
                })
        edges = [{"from": e.src_id, "to": e.dst_id} for e in self._edges]
        payload = {"version": 1, "nodes": nodes, "notes": notes, "edges": edges}
        sp = self._sidecar_path()
        try:
            tmp = sp + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2)
            os.replace(tmp, sp)
        except OSError:
            pass

    def on_node_moved(self, node: QGraphicsItem) -> None:
        for e in self._edges:
            if e.src_item is node or e.dst_item is node:
                e.update_path()
        self._save_timer.start()

    def selected_paths(self) -> list[str]:
        return [it.path for it in self.scene.selectedItems() if isinstance(it, CanvasFileItem)]

    def add_note(self, scene_pos: QPointF | None = None) -> None:
        if not self.cwd:
            return
        text, ok = QInputDialog.getMultiLineText(self, "Add Sticky Note", "Note text:")
        if not ok or not text.strip():
            return
        nid = f"note:{uuid.uuid4().hex[:8]}"
        note = CanvasNoteItem(nid, text.strip(), "gold", self)
        pos = scene_pos or self.view.mapToScene(self.view.viewport().rect().center())
        note.setPos(pos)
        self.scene.addItem(note)
        self._nodes[nid] = note
        self.save_layout()

    def auto_arrange(self) -> None:
        files = [it for it in self._nodes.values() if isinstance(it, CanvasFileItem)]
        files.sort(key=lambda it: (not it.is_dir, it.node_id.lower()))
        cols = max(3, int(math.sqrt(max(1, len(files)))))
        for idx, it in enumerate(files):
            r, c = divmod(idx, cols)
            it.setPos(c * 172 + 24, r * 120 + 24)
        self.fit_view()
        self.save_layout()

    def fit_view(self) -> None:
        rect = self.scene.itemsBoundingRect()
        if not rect.isNull():
            self.scene.setSceneRect(rect.adjusted(-120, -120, 120, 120))
            self.view.fitInView(rect.adjusted(-30, -30, 30, 30), Qt.AspectRatioMode.KeepAspectRatio)

    def _on_node_clicked(self, item: QGraphicsItem, event) -> None:
        connect_mode = self.btn_connect.isChecked() or bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
        if not connect_mode or not isinstance(item, (CanvasFileItem, CanvasNoteItem)):
            self._connect_src = None
            return
        if self._connect_src is None:
            self._connect_src = item
            return
        if self._connect_src is not item:
            edge = CanvasEdgeItem(
                self._connect_src.node_id,
                item.node_id,
                self._connect_src,
                item,
                self.theme,
            )
            self.scene.addItem(edge)
            self._edges.append(edge)
            self.save_layout()
        self._connect_src = None

    def _on_node_double_clicked(self, item: QGraphicsItem) -> None:
        if isinstance(item, CanvasFileItem):
            self.open_path.emit(item.path)
        elif isinstance(item, CanvasNoteItem):
            text, ok = QInputDialog.getMultiLineText(self, "Edit Sticky Note", "Note text:", item.text)
            if ok and text.strip():
                item.text = text.strip()
                item.update()
                self.save_layout()

    def _on_bg_context(self, global_pos, scene_pos) -> None:
        m = QMenu(self)
        m.addAction("Add Sticky Note Here", lambda: self.add_note(scene_pos))
        m.addAction("Auto-Arrange Cards", self.auto_arrange)
        m.addAction("Fit View", self.fit_view)
        m.exec(global_pos)

    def _on_item_context(self, item: QGraphicsItem, global_pos) -> None:
        if isinstance(item, CanvasFileItem):
            paths = self.selected_paths() or [item.path]
            self.context_menu.emit(global_pos, paths, False)
        elif isinstance(item, CanvasNoteItem):
            m = QMenu(self)
            m.addAction("Edit Note", lambda: self._on_node_double_clicked(item))
            cm = m.addMenu("Color")
            for k in NOTE_ACCENTS:
                cm.addAction(k.title(), lambda k=k: (setattr(item, "color_key", k), item.update(), self.save_layout()))
            m.addSeparator()
            m.addAction("Delete Note", lambda: self._delete_node(item))
            m.exec(global_pos)
        elif isinstance(item, CanvasEdgeItem):
            m = QMenu(self)
            m.addAction("Remove Arrow", lambda: self._delete_edge(item))
            m.exec(global_pos)

    def _delete_node(self, item: CanvasNoteItem) -> None:
        for e in list(self._edges):
            if e.src_item is item or e.dst_item is item:
                self._delete_edge(e)
        self.scene.removeItem(item)
        self._nodes.pop(item.node_id, None)
        self.save_layout()

    def _delete_edge(self, edge: CanvasEdgeItem) -> None:
        self.scene.removeItem(edge)
        if edge in self._edges:
            self._edges.remove(edge)
        self.save_layout()
