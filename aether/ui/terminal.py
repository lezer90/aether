"""Synced slide-up PTY terminal drawer (Ctrl+`) with bidirectional cwd sync."""

from __future__ import annotations

import logging
import os
import pty
import re
import shlex
import shutil
import signal
import subprocess
import threading

from PyQt6.QtCore import QObject, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QTextCursor
from PyQt6.QtWidgets import (
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
)

from aether.ui.theme import animate_height

log = logging.getLogger(__name__)

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]")


class _PtySignals(QObject):
    output = pyqtSignal(str)
    exited = pyqtSignal(int)


class TerminalDrawer(QFrame):
    """Collapsible bottom terminal synced bidirectionally with the active FilePane."""

    directory_changed = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("TerminalDrawer")
        self.setMaximumHeight(0)
        self.hide()

        self._master_fd: int | None = None
        self._proc: subprocess.Popen | None = None
        self._reader_thread: threading.Thread | None = None
        self._closing = False
        self._last_cwd = ""
        self._history: list[str] = []
        self._hist_idx = 0
        self._expanded_height = 240

        self._sig = _PtySignals(self)
        self._sig.output.connect(self._append_output)
        self._sig.exited.connect(self._on_proc_exit)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        header = QHBoxLayout()
        header.setContentsMargins(10, 4, 10, 4)
        self.cwd_label = QLabel("Terminal")
        self.cwd_label.setObjectName("GitBadge")
        header.addWidget(self.cwd_label, 1)

        self.sync_cb = QCheckBox("Sync Folder")
        self.sync_cb.setChecked(True)
        header.addWidget(self.sync_cb)

        btn_clear = QPushButton("Clear")
        btn_clear.clicked.connect(lambda: self.output.clear())
        header.addWidget(btn_clear)

        btn_hide = QPushButton("Hide")
        btn_hide.clicked.connect(self.toggle)
        header.addWidget(btn_hide)
        lay.addLayout(header)

        self.output = QPlainTextEdit()
        self.output.setObjectName("TerminalOutput")
        self.output.setReadOnly(True)
        self.output.setMaximumBlockCount(4000)
        lay.addWidget(self.output, 1)

        in_row = QHBoxLayout()
        in_row.setContentsMargins(8, 4, 8, 6)
        prompt = QLabel("❯")
        prompt.setObjectName("GitBadge")
        in_row.addWidget(prompt)
        self.input = QLineEdit()
        self.input.setPlaceholderText("Run command in synced shell (Enter to send, Ctrl+C to interrupt)…")
        self.input.returnPressed.connect(self._send_line)
        self.input.installEventFilter(self)
        in_row.addWidget(self.input, 1)
        lay.addLayout(in_row)

        self._cwd_timer = QTimer(self)
        self._cwd_timer.setInterval(350)
        self._cwd_timer.timeout.connect(self._poll_shell_cwd)

    def ensure_started(self, cwd: str | None = None) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        start_dir = cwd if cwd and os.path.isdir(cwd) else os.path.expanduser("~")
        self._last_cwd = os.path.realpath(start_dir)
        self.cwd_label.setText(f"❯ {start_dir}")
        shell = os.environ.get("SHELL") or "/bin/bash"
        if not shutil.which(shell):
            shell = "/bin/sh"
        try:
            master, slave = pty.openpty()
            env = dict(os.environ)
            env["TERM"] = "xterm-256color"
            self._proc = subprocess.Popen(
                [shell, "-i"],
                stdin=slave,
                stdout=slave,
                stderr=slave,
                cwd=start_dir,
                env=env,
                start_new_session=True,
                close_fds=True,
            )
            os.close(slave)
            self._master_fd = master
            self._closing = False
            self._reader_thread = threading.Thread(target=self._read_loop, args=(master,), daemon=True)
            self._reader_thread.start()
            self._cwd_timer.start()
        except OSError as exc:
            self.output.appendPlainText(f"[terminal error: {exc}]")

    def toggle(self, cwd: str | None = None) -> None:
        if self.isVisible() and self.maximumHeight() > 0:
            self._cwd_timer.stop()
            animate_height(self, 0, duration_ms=160)
        else:
            self.ensure_started(cwd)
            if cwd:
                self.sync_to_directory(cwd)
            self._cwd_timer.start()
            animate_height(self, self._expanded_height, duration_ms=180, on_done=self.input.setFocus)

    def sync_to_directory(self, path: str) -> None:
        if not self.sync_cb.isChecked() or not path or not os.path.isdir(path):
            return
        real = os.path.realpath(path)
        if real == self._last_cwd:
            return
        self._last_cwd = real
        self.cwd_label.setText(f"❯ {path}")
        if self._master_fd is not None and self._proc is not None and self._proc.poll() is None:
            shell_cwd = self._read_proc_cwd()
            if shell_cwd != real:
                try:
                    os.write(self._master_fd, f" cd -- {shlex.quote(path)}\n".encode("utf-8"))
                except OSError:
                    pass

    def _read_proc_cwd(self) -> str:
        if self._proc is None or self._proc.poll() is not None:
            return ""
        try:
            return os.path.realpath(f"/proc/{self._proc.pid}/cwd")
        except OSError:
            return ""

    def _poll_shell_cwd(self) -> None:
        if not self.sync_cb.isChecked() or not self.isVisible():
            return
        cur = self._read_proc_cwd()
        if cur and cur != self._last_cwd and os.path.isdir(cur):
            self._last_cwd = cur
            self.cwd_label.setText(f"❯ {cur}")
            self.directory_changed.emit(cur)

    def _read_loop(self, fd: int) -> None:
        while not self._closing:
            try:
                data = os.read(fd, 4096)
            except OSError:
                break
            if not data:
                break
            text = data.decode("utf-8", "replace")
            self._sig.output.emit(text)
        code = self._proc.poll() if self._proc is not None else 0
        self._sig.exited.emit(code if code is not None else 0)

    def _append_output(self, raw: str) -> None:
        clean = _ANSI_RE.sub("", raw).replace("\r\n", "\n").replace("\r", "")
        if not clean:
            return
        cur = self.output.textCursor()
        cur.movePosition(QTextCursor.MoveOperation.End)
        cur.insertText(clean)
        self.output.setTextCursor(cur)
        self.output.ensureCursorVisible()

    def _on_proc_exit(self, code: int) -> None:
        if not self._closing:
            self._append_output(f"\n[shell exited with code {code}]\n")
        self._cwd_timer.stop()

    def _send_line(self) -> None:
        cmd = self.input.text()
        self.input.clear()
        self.ensure_started()
        if cmd.strip():
            self._history.append(cmd)
            self._hist_idx = len(self._history)
        if self._master_fd is not None:
            try:
                os.write(self._master_fd, (cmd + "\n").encode("utf-8"))
            except OSError:
                pass

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        if obj is self.input and event.type() == event.Type.KeyPress:
            k = event.key()
            mods = event.modifiers()
            if k == Qt.Key.Key_C and (mods & Qt.KeyboardModifier.ControlModifier):
                if self._master_fd is not None:
                    try:
                        os.write(self._master_fd, b"\x03")
                    except OSError:
                        pass
                return True
            if k == Qt.Key.Key_D and (mods & Qt.KeyboardModifier.ControlModifier) and not self.input.text():
                if self._master_fd is not None:
                    try:
                        os.write(self._master_fd, b"\x04")
                    except OSError:
                        pass
                return True
            if k == Qt.Key.Key_Up and self._history:
                self._hist_idx = max(0, self._hist_idx - 1)
                self.input.setText(self._history[self._hist_idx])
                return True
            if k == Qt.Key.Key_Down and self._history:
                self._hist_idx = min(len(self._history), self._hist_idx + 1)
                self.input.setText(self._history[self._hist_idx] if self._hist_idx < len(self._history) else "")
                return True
            if k == Qt.Key.Key_Escape:
                self.toggle()
                return True
        return super().eventFilter(obj, event)

    def shutdown(self) -> None:
        self._closing = True
        self._cwd_timer.stop()
        if self._master_fd is not None:
            try:
                os.close(self._master_fd)
            except OSError:
                pass
            self._master_fd = None
        if self._proc is not None and self._proc.poll() is None:
            try:
                os.killpg(os.getpgid(self._proc.pid), signal.SIGTERM)
                self._proc.wait(timeout=1.0)
            except Exception:  # noqa: BLE001
                try:
                    self._proc.kill()
                except OSError:
                    pass
            self._proc = None
