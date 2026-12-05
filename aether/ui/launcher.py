"""Floating glassmorphic Command Bar & Semantic/Action Launcher (/ , Ctrl+F, Ctrl+P, >)."""

from __future__ import annotations

import html
import os
import threading
import time

from PyQt6.QtCore import QObject, QRectF, QSize, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QAction, QColor, QFont, QKeySequence, QPainter, QTextDocument
from PyQt6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QStyle,
    QStyledItemDelegate,
    QTextBrowser,
    QVBoxLayout,
)

from aether.actions import Action, ActionRouter
from aether.ui.palette import fuzzy
from aether.ui.theme import colors, fade_widget

ROLE_ITEM = Qt.ItemDataRole.UserRole


class _LauncherBridge(QObject):
    results_ready = pyqtSignal(int, list, str)    # gen, items, note
    action_done = pyqtSignal(object)              # ActionResult


class _LauncherDelegate(QStyledItemDelegate):
    def __init__(self, theme: str | dict = "sculk", parent=None):
        super().__init__(parent)
        self.theme = theme

    def sizeHint(self, option, index) -> QSize:  # noqa: N802
        return QSize(option.rect.width(), 54)

    def paint(self, painter: QPainter, option, index) -> None:
        item = index.data(ROLE_ITEM)
        if not isinstance(item, dict):
            return super().paint(painter, option, index)
        c = colors(self.theme)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = option.rect.adjusted(4, 2, -4, -2)
        if option.state & QStyle.StateFlag.State_Selected:
            painter.setBrush(QColor(c["highlight"]))
            painter.setPen(QColor(c["accent"]))
            painter.drawRoundedRect(rect, 8, 8)
        elif option.state & QStyle.StateFlag.State_MouseOver:
            painter.setBrush(QColor(c["alt"]))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRoundedRect(rect, 8, 8)

        title = html.escape(item.get("title", ""))
        badge = html.escape(item.get("badge", ""))
        sub = html.escape(item.get("subtitle", ""))
        badge_col = c["gold"] if item.get("gold_badge") else c["glow"]

        doc = QTextDocument()
        f = QFont(option.font)
        doc.setDefaultFont(f)
        doc.setHtml(
            f"<div style='color:{c['text']}'><b>{title}</b>"
            + (f"&nbsp;&nbsp;<span style='color:{badge_col}'>{badge}</span>" if badge else "")
            + f"</div><div style='color:{c['muted']}; font-size:small'>{sub}</div>"
        )
        doc.setTextWidth(max(80, rect.width() - 16))
        painter.translate(rect.left() + 8, rect.top() + 5)
        doc.drawContents(painter, QRectF(0, 0, max(80, rect.width() - 16), rect.height() - 6))
        painter.restore()


class FloatingLauncher(QFrame):
    """Sleek floating overlay command bar supporting semantic search, >actions, places, and Vim navigation."""

    open_file_requested = pyqtSignal(str, int)     # path, line
    navigate_requested = pyqtSignal(str)
    copied_clipboard = pyqtSignal(str)
    closed = pyqtSignal()

    MODES = (
        ("all", "All Semantic"),
        ("code", "Code"),
        ("notes", "Notes & PDFs"),
        ("clipboard", "Clipboard"),
        ("actions", "Actions >"),
    )

    def __init__(self, cfg, backend_getter, actions_getter, places_getter, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self.backend_getter = backend_getter
        self.actions_getter = actions_getter
        self.places_getter = places_getter
        self.router = ActionRouter(cfg, self._daemon_from_backend)
        self.mode = "all"
        self._gen = 0
        self._bridge = _LauncherBridge(self)
        self._bridge.results_ready.connect(self._on_results)
        self._bridge.action_done.connect(self._on_action_done)

        self.setObjectName("FloatingLauncher")
        self.setFixedWidth(680)
        self.setMaximumHeight(480)
        self.hide()

        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 12, 12, 10)
        lay.setSpacing(8)

        # Mode tabs
        tab_row = QHBoxLayout()
        tab_row.setSpacing(4)
        self._mode_group = QButtonGroup(self)
        self._mode_btns: dict[str, QPushButton] = {}
        for key, label in self.MODES:
            btn = QPushButton(label)
            btn.setObjectName("SidebarTabBtn")
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self._mode_group.addButton(btn)
            self._mode_btns[key] = btn
            btn.clicked.connect(lambda _=False, k=key: self.set_mode(k))
            tab_row.addWidget(btn)
        tab_row.addStretch(1)
        self.hint_lbl = QLabel("j/k nav · Enter open · Esc close")
        self.hint_lbl.setObjectName("Hint")
        tab_row.addWidget(self.hint_lbl)
        lay.addLayout(tab_row)
        self._mode_btns["all"].setChecked(True)

        # Input
        self.edit = QLineEdit()
        self.edit.setObjectName("FloatingLauncherInput")
        self.edit.setPlaceholderText("Search semantically, jump to folders, or type >command…")
        self.edit.setClearButtonEnabled(True)
        self.edit.textChanged.connect(self._on_text_changed)
        self.edit.returnPressed.connect(self._activate_current)
        self.edit.installEventFilter(self)
        lay.addWidget(self.edit)

        # Status
        self.status_lbl = QLabel()
        self.status_lbl.setObjectName("Hint")
        lay.addWidget(self.status_lbl)

        # Results list
        self.list = QListWidget()
        self.list.setItemDelegate(_LauncherDelegate(cfg.theme, self.list))
        self.list.setMouseTracking(True)
        self.list.itemActivated.connect(lambda *_: self._activate_current())
        self.list.installEventFilter(self)
        lay.addWidget(self.list, 1)

        # Shell output pane (for >sh)
        self.shell_out = QTextBrowser()
        self.shell_out.setMaximumHeight(160)
        self.shell_out.hide()
        lay.addWidget(self.shell_out)

        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(max(100, int(cfg.search_debounce_ms)))
        self._debounce.timeout.connect(self._run_query)

    def _daemon_from_backend(self):
        b = self.backend_getter()
        return getattr(b, "daemon", None) if b is not None else None

    def set_theme(self, theme) -> None:
        d = self.list.itemDelegate()
        if isinstance(d, _LauncherDelegate):
            d.theme = theme
            self.list.viewport().update()

    def open_launcher(self, initial_text: str = "", mode: str = "all") -> None:
        self.shell_out.hide()
        self.set_mode(mode, trigger=False)
        if initial_text:
            self.edit.setText(initial_text)
            self.edit.setCursorPosition(len(initial_text))
        else:
            self.edit.clear()
        self.reposition()
        fade_widget(self, True, duration_ms=140)
        self.edit.setFocus()
        self._run_query()

    def close_launcher(self) -> None:
        self._debounce.stop()
        if self.isVisible():
            fade_widget(self, False, duration_ms=110)
            self.closed.emit()

    def reposition(self) -> None:
        p = self.parentWidget()
        if p is None:
            return
        w = min(720, max(420, p.width() - 80))
        self.setFixedWidth(w)
        x = (p.width() - w) // 2
        y = 58
        self.move(x, y)
        self.raise_()

    def set_mode(self, mode: str, trigger: bool = True) -> None:
        self.mode = mode
        if mode in self._mode_btns:
            self._mode_btns[mode].setChecked(True)
        if mode == "actions" and not self.edit.text().lstrip().startswith(">"):
            self.edit.setText(">")
        if trigger:
            self._run_query()

    def _on_text_changed(self, text: str) -> None:
        if text.lstrip().startswith(">"):
            self._debounce.stop()
            self._run_query()
        else:
            self._debounce.start()

    def _run_query(self) -> None:
        self._gen += 1
        gen = self._gen
        text = self.edit.text().strip()

        if ActionRouter.is_command(text) or self.mode == "actions":
            q = text if ActionRouter.is_command(text) else f">{text}"
            acts = self.router.suggest(q)
            items = [{
                "kind": "router_action",
                "title": a.title,
                "subtitle": a.subtitle,
                "badge": a.kind.upper(),
                "gold_badge": a.kind == "project",
                "action_obj": a,
            } for a in acts]
            if not text.lstrip().startswith(">"):
                for act in self.actions_getter():
                    if act.isEnabled() and act.text():
                        s = fuzzy(text, act.text().replace("&", ""))
                        if s is not None:
                            sc = act.shortcut().toString(QKeySequence.SequenceFormat.NativeText)
                            items.append({
                                "kind": "qt_action",
                                "title": act.text().replace("&", ""),
                                "subtitle": "Aether UI Command",
                                "badge": sc,
                                "gold_badge": False,
                                "qt_action": act,
                            })
            self._populate(items, f"{len(items)} command{'s' if len(items) != 1 else ''}")
            return

        if self.mode == "clipboard":
            self._run_semantic(gen, text, category="clipboard")
            return

        if self.mode in ("code", "notes") and text:
            cat = "code" if self.mode == "code" else ["notes", "pdf"]
            self._run_semantic(gen, text, category=cat)
            return

        if not text:
            # Show Places + UI commands immediately
            items = []
            for label, path in self.places_getter():
                items.append({
                    "kind": "place",
                    "title": f"Go to {label}",
                    "subtitle": path,
                    "badge": "PLACE",
                    "gold_badge": False,
                    "path": path,
                })
            for act in self.actions_getter()[:15]:
                if act.isEnabled() and act.text():
                    sc = act.shortcut().toString(QKeySequence.SequenceFormat.NativeText)
                    items.append({
                        "kind": "qt_action",
                        "title": act.text().replace("&", ""),
                        "subtitle": "Command",
                        "badge": sc,
                        "gold_badge": False,
                        "qt_action": act,
                    })
            self._populate(items, "Places & Commands — type to search files & semantics, or > for shell/actions")
            return

        # Combine fuzzy places/commands + semantic search
        self._run_semantic(gen, text, category=None)

    def _run_semantic(self, gen: int, text: str, category) -> None:
        backend = self.backend_getter()
        # Instant local place + action matches
        instant: list[dict] = []
        if category != "clipboard":
            for label, path in self.places_getter():
                s = fuzzy(text, label)
                if s is not None:
                    instant.append({
                        "kind": "place",
                        "title": label,
                        "subtitle": path,
                        "badge": "FOLDER",
                        "gold_badge": False,
                        "path": path,
                    })
            for act in self.actions_getter():
                if act.isEnabled() and act.text():
                    s = fuzzy(text, act.text().replace("&", ""))
                    if s is not None and s >= 80:
                        sc = act.shortcut().toString(QKeySequence.SequenceFormat.NativeText)
                        instant.append({
                            "kind": "qt_action",
                            "title": act.text().replace("&", ""),
                            "subtitle": "Command",
                            "badge": sc,
                            "gold_badge": False,
                            "qt_action": act,
                        })

        if backend is None:
            self._populate(instant, "Content index unavailable — showing places & commands")
            return

        self.status_lbl.setText("Searching semantic index…")

        def work():
            try:
                if category == "clipboard" and not text:
                    hits = backend.clipboard_history(100)
                else:
                    hits = backend.search(text, category, int(self.cfg.search_limit))
                    if category != "clipboard":
                        hits = [r for r in hits if r.category != "clipboard"]
                out = list(instant)
                for r in hits:
                    score = f"{round(r.score * 100)}%" if r.score is not None else "MATCH"
                    if r.category == "clipboard":
                        ts = time.strftime("%Y-%m-%d %H:%M", time.localtime(r.timestamp))
                        out.append({
                            "kind": "clipboard",
                            "title": r.title,
                            "subtitle": f"{ts} · {' '.join(r.text.split())[:140]}",
                            "badge": "CLIP",
                            "gold_badge": True,
                            "text": r.text,
                        })
                    else:
                        where = f"{r.path}:{r.line}" if r.line else r.path
                        snippet = " ".join(r.text.split())[:120]
                        out.append({
                            "kind": "semantic",
                            "title": f"{os.path.basename(r.path)}:{r.line}" if r.line else os.path.basename(r.path),
                            "subtitle": f"{where}  —  {snippet}",
                            "badge": score,
                            "gold_badge": r.score is not None,
                            "path": r.path,
                            "line": r.line or 0,
                        })
                self._bridge.results_ready.emit(gen, out, f"{len(hits)} semantic hits")
            except Exception as exc:  # noqa: BLE001
                self._bridge.results_ready.emit(gen, instant, f"Search error: {exc}")

        threading.Thread(target=work, daemon=True).start()

    def _on_results(self, gen: int, items: list[dict], note: str) -> None:
        if gen == self._gen:
            self._populate(items, note)

    def _populate(self, items: list[dict], note: str) -> None:
        self.list.clear()
        for it_data in items[:80]:
            li = QListWidgetItem()
            li.setData(ROLE_ITEM, it_data)
            self.list.addItem(li)
        if self.list.count():
            self.list.setCurrentRow(0)
        self.status_lbl.setText(note)

    def _activate_current(self) -> None:
        it = self.list.currentItem()
        if not it:
            return
        data = it.data(ROLE_ITEM)
        if not isinstance(data, dict):
            return
        kind = data.get("kind")
        if kind == "place":
            self.close_launcher()
            self.navigate_requested.emit(data["path"])
        elif kind == "qt_action":
            self.close_launcher()
            data["qt_action"].trigger()
        elif kind == "semantic":
            self.close_launcher()
            self.open_file_requested.emit(data["path"], int(data.get("line", 0)))
        elif kind == "clipboard":
            QApplication.clipboard().setText(data["text"])
            self.copied_clipboard.emit("Copied clipboard history item")
            self.close_launcher()
        elif kind == "router_action":
            act: Action = data["action_obj"]
            if act.run is None:
                self.edit.setText(act.completion)
                self.edit.setFocus()
                return
            self.status_lbl.setText(f"Running {act.title}…")
            threading.Thread(
                target=lambda: self._bridge.action_done.emit(act.run()),
                daemon=True,
            ).start()

    def _on_action_done(self, res) -> None:
        self.status_lbl.setText(res.message)
        if res.output:
            self.shell_out.show()
            self.shell_out.setPlainText(res.output)
        elif res.ok:
            self.close_launcher()

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        if event.type() == event.Type.KeyPress:
            k = event.key()
            mods = event.modifiers()
            if k == Qt.Key.Key_Escape:
                self.close_launcher()
                return True
            if obj is self.edit:
                if k == Qt.Key.Key_Down or (k == Qt.Key.Key_J and mods & Qt.KeyboardModifier.ControlModifier):
                    self._move_row(1)
                    return True
                if k == Qt.Key.Key_Up or (k == Qt.Key.Key_K and mods & Qt.KeyboardModifier.ControlModifier):
                    self._move_row(-1)
                    return True
                if k == Qt.Key.Key_Tab and self.list.count():
                    self.list.setFocus()
                    return True
            elif obj is self.list:
                if k == Qt.Key.Key_J:
                    self._move_row(1)
                    return True
                if k == Qt.Key.Key_K:
                    self._move_row(-1)
                    return True
                if k in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_L):
                    self._activate_current()
                    return True
                if k == Qt.Key.Key_H:
                    self.edit.setFocus()
                    return True
        return super().eventFilter(obj, event)

    def _move_row(self, delta: int) -> None:
        cnt = self.list.count()
        if not cnt:
            return
        cur = self.list.currentRow()
        nxt = max(0, min(cnt - 1, cur + delta))
        self.list.setCurrentRow(nxt)
