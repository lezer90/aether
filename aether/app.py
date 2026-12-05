"""Command-line entry point: ``aether [PATH...]``, ``aether --service``, ``aether --install-service``."""

from __future__ import annotations

import argparse
import logging
import os
import sys

from aether import APP_ID, APP_NAME, __version__


def _setup_logging(verbose: bool) -> None:
    from aether.config import state_dir
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    try:
        handlers.append(logging.FileHandler(os.path.join(state_dir(), "aether.log"), encoding="utf-8"))
    except OSError:
        pass
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO, handlers=handlers,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="aether", description=f"{APP_NAME} file manager")
    ap.add_argument("paths", nargs="*", help="folders (or files) to open; file:// URIs work too")
    ap.add_argument("--version", action="version", version=f"{APP_NAME} {__version__}")
    ap.add_argument("--service", action="store_true", help="run the background indexing service (no window)")
    ap.add_argument("--install-service", action="store_true",
                    help="install and start the background indexing service (systemd --user)")
    ap.add_argument("--uninstall-service", action="store_true", help="stop and remove the background service")
    ap.add_argument("--config", help="use another config.json")
    ap.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    args = ap.parse_args(argv)
    _setup_logging(args.verbose)

    if args.service:
        from aether.service import run_service
        return run_service()
    if args.install_service or args.uninstall_service:
        from aether import service
        try:
            if args.install_service:
                service.install_service()
                print("Background indexing service installed and started (aether-indexer.service).")
            else:
                service.uninstall_service()
                print("Background indexing service removed.")
            return 0
        except (OSError, RuntimeError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1

    try:
        from PyQt6.QtWidgets import QApplication
    except ImportError:
        print("PyQt6 is not installed. On Arch: sudo pacman -S python-pyqt6", file=sys.stderr)
        return 1
    from urllib.parse import unquote

    from aether import config
    from aether.ui import theme
    from aether.ui.icons import app_icon, setup_icon_theme
    from aether.ui.mainwindow import MainWindow

    paths = []
    for p in args.paths:
        if p.startswith("file://"):
            p = unquote(p[7:])
        paths.append(os.path.abspath(os.path.expanduser(p)))

    cfg = config.load(args.config)
    app = QApplication([sys.argv[0]])
    app.setApplicationName(APP_ID)
    app.setApplicationDisplayName(APP_NAME)
    app.setApplicationVersion(__version__)
    app.setDesktopFileName(APP_ID)
    app.setOrganizationName(APP_ID)
    app.setStyle("Fusion")
    app.setPalette(theme.palette(cfg.theme))
    app.setStyleSheet(theme.load_active_qss(cfg.theme, cfg.glass_opacity))
    setup_icon_theme(cfg.icon_theme, theme.is_dark(cfg.theme))
    app.setWindowIcon(app_icon())

    win = MainWindow(cfg, paths)
    win.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
