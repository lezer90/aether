"""Directory time-travel timeline slider and visual Undo diff preview dialog."""

from __future__ import annotations

import datetime as _dt
import html
import os
import threading

from PyQt6.QtCore import QObject, Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QSlider,
    QSplitter,
    QTextBrowser,
    QVBoxLayout,
)

from aether.history import PersistentUndoDB, Snapshot, TimeTravelStore, UndoEntry, detect_filesystem
from aether.ui.icons import icon
from aether.ui.theme import colors


class _TimelineSignals(QObject):
    loaded = pyqtSignal(str, str, list)           # dir_path, fs_type, list[Snapshot]
    created = pyqtSignal(str, object, str)         # dir_path, Snapshot | None, error
    diffed = pyqtSignal(str, object)               # snap_id, SnapshotDiff
    restored = pyqtSignal(str, int, str)           # dir_path, count, error


class TimelineBar(QFrame):
    """Collapsible directory time-travel slider backed by Btrfs/ZFS or shadow snapshots."""

    restored_dir = pyqtSignal(str)
    message = pyqtSignal(str)

    def __init__(self, store: TimeTravelStore, parent=None):
        super().__init__(parent)
        self.store = store
        self.setObjectName("TimelineBar")
        self.cwd = ""
        self.snapshots: list[Snapshot] = []
        self._sig = _TimelineSignals(self)
        self._sig.loaded.connect(self._on_loaded)
        self._sig.created.connect(self._on_created)
        self._sig.diffed.connect(self._on_diffed)
        self._sig.restored.connect(self._on_restored)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 6, 10, 6)
        lay.setSpacing(10)

        self.fs_badge = QLabel("Timeline")
        self.fs_badge.setObjectName("GitBadge")
        lay.addWidget(self.fs_badge)

        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setMinimum(0)
        self.slider.setMaximum(0)
        self.slider.setEnabled(False)
        self.slider.valueChanged.connect(self._on_slide)
        lay.addWidget(self.slider, 1)

        self.info = QLabel("No snapshots yet")
        self.info.setObjectName("Hint")
        self.info.setMinimumWidth(220)
        lay.addWidget(self.info)

        self.btn_snap = QPushButton("Take Snapshot")
        self.btn_snap.setIcon(icon("document-save"))
        self.btn_snap.clicked.connect(self.take_snapshot)
        lay.addWidget(self.btn_snap)

        self.btn_restore = QPushButton("Restore")
        self.btn_restore.setIcon(icon("edit-undo"))
        self.btn_restore.setEnabled(False)
        self.btn_restore.clicked.connect(self.restore_current)
        lay.addWidget(self.btn_restore)

        self.btn_close = QPushButton("×")
        self.btn_close.setFixedWidth(28)
        self.btn_close.clicked.connect(self.hide)
        lay.addWidget(self.btn_close)

    def set_directory(self, path: str) -> None:
        self.cwd = path if path and os.path.isdir(path) else ""
        if not self.cwd:
            self.snapshots = []
            self.slider.setEnabled(False)
            self.btn_snap.setEnabled(False)
            self.btn_restore.setEnabled(False)
            self.info.setText("Unavailable here")
            return
        self.btn_snap.setEnabled(True)
        target = self.cwd

        def work():
            fs = detect_filesystem(target)
            snaps = self.store.list_snapshots(target)
            self._sig.loaded.emit(target, fs, snaps)

        threading.Thread(target=work, daemon=True).start()

    def _on_loaded(self, target: str, fs_type: str, snaps: list[Snapshot]) -> None:
        if target != self.cwd:
            return
        self.snapshots = snaps
        mode_tag = "CoW" if fs_type in ("btrfs", "zfs") else "shadow"
        self.fs_badge.setText(f"⏱ {fs_type} ({mode_tag})")
        if not snaps:
            self.slider.setRange(0, 0)
            self.slider.setEnabled(False)
            self.btn_restore.setEnabled(False)
            self.info.setText("No snapshots for this folder")
            return
        self.slider.blockSignals(True)
        self.slider.setRange(0, len(snaps) - 1)
        self.slider.setValue(len(snaps) - 1)
        self.slider.setEnabled(True)
        self.slider.blockSignals(False)
        self.btn_restore.setEnabled(True)
        self._on_slide(len(snaps) - 1)

    def _on_slide(self, idx: int) -> None:
        if not (0 <= idx < len(self.snapshots)):
            return
        snap = self.snapshots[idx]
        self.info.setText(f"{snap.time_label} · {snap.file_count} files ({snap.backend})")
        target = self.cwd

        def work():
            diff = self.store.diff_snapshot(snap, target)
            self._sig.diffed.emit(snap.id, diff)

        threading.Thread(target=work, daemon=True).start()

    def _on_diffed(self, snap_id: str, diff) -> None:
        idx = self.slider.value()
        if not (0 <= idx < len(self.snapshots)) or self.snapshots[idx].id != snap_id:
            return
        snap = self.snapshots[idx]
        changes = f"+{len(diff.added)} ~{len(diff.modified)} -{len(diff.removed)}"
        self.info.setText(f"{snap.time_label} · {snap.file_count} files · diff {changes}")

    def take_snapshot(self) -> None:
        if not self.cwd:
            return
        target = self.cwd
        self.btn_snap.setEnabled(False)
        self.info.setText("Capturing snapshot…")

        def work():
            try:
                snap = self.store.create_snapshot(target)
                self._sig.created.emit(target, snap, "")
            except Exception as exc:  # noqa: BLE001
                self._sig.created.emit(target, None, str(exc))

        threading.Thread(target=work, daemon=True).start()

    def _on_created(self, target: str, snap: Snapshot | None, err: str) -> None:
        self.btn_snap.setEnabled(True)
        if err:
            self.message.emit(f"Snapshot failed: {err}")
            self.set_directory(self.cwd)
            return
        if target == self.cwd and snap is not None:
            self.message.emit(f"Captured {snap.backend} snapshot ({snap.file_count} files)")
            self.set_directory(self.cwd)

    def restore_current(self) -> None:
        idx = self.slider.value()
        if not self.cwd or not (0 <= idx < len(self.snapshots)):
            return
        snap = self.snapshots[idx]
        diff = self.store.diff_snapshot(snap, self.cwd)
        summary = (
            f"Restore snapshot from {snap.time_label} ({snap.backend}) into:\n{self.cwd}\n\n"
            f"Changes relative to snapshot:\n"
            f"  • {len(diff.removed)} deleted files will be restored\n"
            f"  • {len(diff.modified)} modified files will be reverted\n"
            f"  • {len(diff.added)} newer files remain untouched"
        )
        if QMessageBox.question(self, "Restore Snapshot", summary) != QMessageBox.StandardButton.Yes:
            return
        target = self.cwd
        self.btn_restore.setEnabled(False)

        def work():
            try:
                cnt = self.store.restore_snapshot(snap, target)
                self._sig.restored.emit(target, cnt, "")
            except Exception as exc:  # noqa: BLE001
                self._sig.restored.emit(target, 0, str(exc))

        threading.Thread(target=work, daemon=True).start()

    def _on_restored(self, target: str, count: int, err: str) -> None:
        self.btn_restore.setEnabled(True)
        if err:
            QMessageBox.warning(self, "Restore Snapshot", err)
            return
        self.message.emit(f"Restored {count} files from snapshot")
        self.restored_dir.emit(target)


# =========================================================================== persistent undo diff dialog


class UndoPreviewDialog(QDialog):
    """Visual diff preview of cross-reboot SQLite undo entries before restoring."""

    def __init__(self, db: PersistentUndoDB, theme: str | dict = "sculk", parent=None):
        super().__init__(parent)
        self.db = db
        self.theme = theme
        self.entries: list[UndoEntry] = db.list_pending(30)
        self.chosen: UndoEntry | None = self.entries[0] if self.entries else None
        self.setWindowTitle("Undo History & Diff Preview")
        self.resize(740, 440)

        lay = QVBoxLayout(self)
        split = QSplitter(Qt.Orientation.Horizontal)
        lay.addWidget(split, 1)

        self.list = QListWidget()
        for e in self.entries:
            ts = _dt.datetime.fromtimestamp(e.timestamp).strftime("%Y-%m-%d %H:%M")
            it = QListWidgetItem(f"{e.label}\n{ts} · {e.kind}")
            it.setData(Qt.ItemDataRole.UserRole, e)
            self.list.addItem(it)
        self.list.currentItemChanged.connect(self._on_select)
        split.addWidget(self.list)

        self.diff_view = QTextBrowser()
        split.addWidget(self.diff_view)
        split.setSizes([240, 500])

        bb = QDialogButtonBox()
        self.btn_restore = bb.addButton("Restore Selected", QDialogButtonBox.ButtonRole.AcceptRole)
        bb.addButton(QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

        if self.entries:
            self.list.setCurrentRow(0)
        else:
            self.btn_restore.setEnabled(False)
            self.diff_view.setPlainText("No undoable operations recorded.")

    def _on_select(self, cur: QListWidgetItem | None, _prev) -> None:
        if cur is None:
            return
        entry: UndoEntry = cur.data(Qt.ItemDataRole.UserRole)
        self.chosen = entry
        c = colors(self.theme)
        lines_html = []
        for raw in entry.diff_preview.splitlines():
            esc = html.escape(raw)
            if raw.startswith("+") and not raw.startswith("+++"):
                lines_html.append(f"<div style='color:{c['ok']}'>{esc}</div>")
            elif raw.startswith("-") and not raw.startswith("---"):
                lines_html.append(f"<div style='color:{c['error']}'>{esc}</div>")
            elif "-->" in raw or raw.startswith("  Restore"):
                lines_html.append(f"<div style='color:{c['glow']}'>{esc}</div>")
            else:
                lines_html.append(f"<div style='color:{c['text']}'>{esc}</div>")
        self.diff_view.setHtml(
            f"<pre style='font-family:monospace; font-size:12px;'>{''.join(lines_html)}</pre>"
        )
