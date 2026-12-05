"""Command palette (Ctrl+P): every action, bookmark and recent folder, fuzzy-searchable."""

from __future__ import annotations

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QAction, QKeySequence
from PyQt6.QtWidgets import QDialog, QLineEdit, QListWidget, QListWidgetItem, QVBoxLayout


def fuzzy(query: str, text: str) -> float | None:
    """Subsequence match score (higher is better), None if no match."""
    q, t = query.lower(), text.lower()
    if not q:
        return 0.0
    if q in t:
        return 100.0 - t.index(q) - len(t) * 0.01
    pos, score, prev = 0, 0.0, -2
    for ch in q:
        i = t.find(ch, pos)
        if i < 0:
            return None
        score += 3 if i == prev + 1 else (2 if i == 0 or t[i - 1] in " ./-_" else 1)
        prev, pos = i, i + 1
    return score - len(t) * 0.01


class CommandPalette(QDialog):
    def __init__(self, actions: list[QAction], places: list[tuple[str, str]], navigate, parent=None):
        super().__init__(parent, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self.navigate = navigate
        self.entries: list[tuple[str, str, object]] = []   # (text, hint, action|path)
        for a in actions:
            if a.isEnabled() and a.text():
                shortcut = a.shortcut().toString(QKeySequence.SequenceFormat.NativeText)
                self.entries.append((a.text().replace("&", ""), shortcut, a))
        for label, path in places:
            self.entries.append((f"Go to {label}", path, path))
        lay = QVBoxLayout(self)
        lay.setContentsMargins(8, 8, 8, 8)
        self.edit = QLineEdit()
        self.edit.setPlaceholderText("Type a command or a place…")
        self.edit.textChanged.connect(self._fill)
        self.edit.returnPressed.connect(self._run)
        self.edit.installEventFilter(self)
        lay.addWidget(self.edit)
        self.list = QListWidget()
        self.list.itemActivated.connect(lambda *_: self._run())
        lay.addWidget(self.list)
        self.resize(560, 420)
        self._fill("")

    def _fill(self, text: str) -> None:
        self.list.clear()
        scored = []
        for e in self.entries:
            s = fuzzy(text, e[0])
            if s is not None:
                scored.append((s, e))
        scored.sort(key=lambda x: -x[0])
        for _s, (label, hint, target) in scored[:60]:
            it = QListWidgetItem(f"{label}" + (f"    {hint}" if hint else ""))
            if isinstance(target, QAction):
                it.setIcon(target.icon())
            it.setData(Qt.ItemDataRole.UserRole, target)
            self.list.addItem(it)
        if self.list.count():
            self.list.setCurrentRow(0)

    def _run(self) -> None:
        it = self.list.currentItem()
        if not it:
            return
        target = it.data(Qt.ItemDataRole.UserRole)
        self.accept()
        if isinstance(target, QAction):
            target.trigger()
        else:
            self.navigate(target)

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        if obj is self.edit and event.type() == event.Type.KeyPress:
            k = event.key()
            if k in (Qt.Key.Key_Down, Qt.Key.Key_Up):
                row = self.list.currentRow() + (1 if k == Qt.Key.Key_Down else -1)
                self.list.setCurrentRow(max(0, min(self.list.count() - 1, row)))
                return True
            if k == Qt.Key.Key_Escape:
                self.reject()
                return True
        return super().eventFilter(obj, event)
