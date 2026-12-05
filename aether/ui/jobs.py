"""Running file operations: progress widget in the status bar, conflict prompts, completion signals."""

from __future__ import annotations

from PyQt6.QtCore import QObject, Qt, QTimer, pyqtSignal
from PyQt6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QProgressBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
    QWidgetAction,
)

from aether.fileops import Job
from aether.ui.icons import icon
from aether.ui.pane import human_size


def _eta(seconds: float | None) -> str:
    if seconds is None:
        return ""
    s = int(seconds)
    if s < 60:
        return f"{s}s left"
    if s < 3600:
        return f"{s // 60}m {s % 60:02d}s left"
    return f"{s // 3600}h {(s % 3600) // 60:02d}m left"


class JobRow(QFrame):
    def __init__(self, job: Job, parent=None):
        super().__init__(parent)
        self.job = job
        lay = QVBoxLayout(self)
        lay.setContentsMargins(8, 6, 8, 6)
        top = QHBoxLayout()
        self.title = QLabel(job.label)
        top.addWidget(self.title, 1)
        cancel = QToolButton()
        cancel.setIcon(icon("dialog-cancel"))
        cancel.setAutoRaise(True)
        cancel.setToolTip("Cancel")
        cancel.clicked.connect(job.cancel)
        top.addWidget(cancel)
        lay.addLayout(top)
        self.bar = QProgressBar()
        self.bar.setRange(0, 1000)
        self.bar.setTextVisible(False)
        lay.addWidget(self.bar)
        self.detail = QLabel()
        self.detail.setObjectName("Hint")
        lay.addWidget(self.detail)
        self.setMinimumWidth(360)

    def refresh(self) -> None:
        j = self.job
        if j.total_bytes or j.total_items:
            self.bar.setRange(0, 1000)
            self.bar.setValue(int(j.fraction * 1000))
        else:
            self.bar.setRange(0, 0)  # busy
        bits = []
        if j.total_bytes:
            bits.append(f"{human_size(j.done_bytes)} of {human_size(j.total_bytes)}")
            if j.speed > 0:
                bits.append(f"{human_size(int(j.speed))}/s")
            if j.eta is not None:
                bits.append(_eta(j.eta))
        elif j.total_items:
            bits.append(f"{j.done_items} of {j.total_items}")
        if j.current:
            bits.append(j.current)
        self.detail.setText("  ·  ".join(bits))


class JobManager(QObject):
    """Owns running jobs; polls them on the GUI thread (jobs never touch Qt)."""

    finished = pyqtSignal(object)        # Job
    conflict = pyqtSignal(object, object)  # Job, ConflictRequest
    changed = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.jobs: list[Job] = []
        self._asked: set[int] = set()
        self.timer = QTimer(self)
        self.timer.setInterval(120)
        self.timer.timeout.connect(self._poll)

    def start(self, job: Job) -> Job:
        job.conflict_handler = lambda req: None   # the request is picked up by _poll
        self.jobs.append(job)
        job.start()
        self.timer.start()
        self.changed.emit()
        return job

    def _poll(self) -> None:
        for job in list(self.jobs):
            req = job.conflict
            if req is not None and id(req) not in self._asked and not req.event.is_set():
                self._asked.add(id(req))
                self.conflict.emit(job, req)
            if job.finished:
                self.jobs.remove(job)
                self.finished.emit(job)
                self.changed.emit()
        if not self.jobs:
            self.timer.stop()
            self._asked.clear()
        else:
            self.changed.emit()

    def cancel_all(self) -> None:
        for j in self.jobs:
            j.cancel()


class JobsIndicator(QWidget):
    """Compact progress in the status bar; click to see each job and cancel it."""

    def __init__(self, manager: JobManager, parent=None):
        super().__init__(parent)
        self.manager = manager
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.label = QLabel()
        self.bar = QProgressBar()
        self.bar.setFixedWidth(140)
        self.bar.setRange(0, 1000)
        self.bar.setTextVisible(False)
        self.button = QToolButton()
        self.button.setAutoRaise(True)
        self.button.setText("Details")
        self.button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        self.button.clicked.connect(self._show_menu)
        lay.addWidget(self.label)
        lay.addWidget(self.bar)
        lay.addWidget(self.button)
        self.rows: dict[int, JobRow] = {}
        self.menu: QMenu | None = None
        manager.changed.connect(self.refresh)
        self.hide()

    def refresh(self) -> None:
        jobs = self.manager.jobs
        self.setVisible(bool(jobs))
        if not jobs:
            if self.menu:
                self.menu.close()
            return
        if len(jobs) == 1:
            self.label.setText(jobs[0].label)
        else:
            self.label.setText(f"{len(jobs)} operations")
        total = sum(j.total_bytes for j in jobs)
        done = sum(j.done_bytes for j in jobs)
        frac = (done / total) if total else (sum(j.fraction for j in jobs) / len(jobs))
        self.bar.setValue(int(frac * 1000))
        for j in jobs:
            row = self.rows.get(id(j))
            if row:
                row.refresh()

    def _show_menu(self) -> None:
        self.menu = QMenu(self)
        self.rows.clear()
        for j in self.manager.jobs:
            row = JobRow(j)
            row.refresh()
            act = QWidgetAction(self.menu)
            act.setDefaultWidget(row)
            self.menu.addAction(act)
            self.rows[id(j)] = row
        if len(self.manager.jobs) > 1:
            self.menu.addSeparator()
            self.menu.addAction(icon("dialog-cancel"), "Cancel All", self.manager.cancel_all)
        self.menu.aboutToHide.connect(self.rows.clear)
        self.menu.popup(self.mapToGlobal(self.rect().topLeft()))
