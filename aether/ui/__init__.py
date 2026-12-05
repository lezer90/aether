"""Qt user interface."""

from __future__ import annotations

import os
import sys


def restart_app() -> None:
    """Replace the running process with a fresh one (used after updates).

    For managed installs ``~/.local/bin/aether`` resolves the ``current`` symlink, so the
    new process starts the new version.
    """
    from PyQt6.QtWidgets import QApplication

    app = QApplication.instance()
    win = next((w for w in QApplication.topLevelWidgets() if hasattr(w, "save_session")), None)
    if win is not None:
        win.save_session()
    launcher = os.path.expanduser("~/.local/bin/aether")
    argv = [launcher] if os.access(launcher, os.X_OK) else [sys.executable, "-m", "aether"]
    if app is not None:
        app.closeAllWindows()
    os.execv(argv[0], argv)
