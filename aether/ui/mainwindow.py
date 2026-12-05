"""The Aether main window: tabs with split panes, sidebar, info panel, menus, toolbar and all actions."""

from __future__ import annotations

import base64
import json
import logging
import os
import shlex
import subprocess
import sys
import threading
import time

from PyQt6.QtCore import QByteArray, QMimeData, QObject, QSize, Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QAction, QIcon, QKeySequence
from PyQt6.QtWidgets import (
    QApplication,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QTabWidget,
    QToolBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from aether import (
    APP_NAME,
    __version__,
    actions,
    archives,
    devices,
    fileops,
    git_radar,
    history,
    sandbox,
    trash,
    updater,
)
from aether.apps import AppRegistry, launch, launch_command
from aether.config import state_dir
from aether.keybindings import ACTIONS, BY_ID, VIEW_SCOPED, Keymap
from aether.ui import theme as theme_mod
from aether.ui.dialogs import (
    AboutDialog,
    BatchRenameDialog,
    CompressDialog,
    ConflictDialog,
    NameDialog,
    OpenWithDialog,
    PassphraseDialog,
    PropertiesDialog,
    UpdateDialog,
    mime_of,
)
from aether.ui.icons import app_icon, icon, setup_icon_theme
from aether.ui.infopanel import InfoPanel
from aether.ui.jobs import JobManager, JobsIndicator
from aether.ui.launcher import FloatingLauncher
from aether.ui.palette import CommandPalette
from aether.ui.pane import SEARCH, TRASH, FilePane
from aether.ui.search import SearchView
from aether.ui.settings import SettingsDialog
from aether.ui.sidebar import SidebarPanel, user_dirs
from aether.ui.terminal import TerminalDrawer
from aether.ui.timeline import TimelineBar, UndoPreviewDialog
from aether.ui.views import ThumbnailManager

log = logging.getLogger(__name__)

EXECUTABLE_MIMES = {"application/x-executable", "application/vnd.appimage", "application/x-sharedlib",
                    "application/x-pie-executable"}


class _Invoker(QObject):
    """Run a callable on the GUI thread (worker threads emit; Qt queues it)."""
    call = pyqtSignal(object)

    def __init__(self):
        super().__init__()
        self.call.connect(lambda fn: fn())


class TabPage(QSplitter):
    """One tab: one pane, or two side by side."""

    def __init__(self, window: "MainWindow", location: str, second: str | None = None):
        super().__init__(Qt.Orientation.Horizontal)
        self.main = window
        self.setChildrenCollapsible(False)
        self.panes: list[FilePane] = []
        self.active: FilePane = self.add_pane(location)
        if second:
            self.add_pane(second)

    def add_pane(self, location: str) -> FilePane:
        pane = self.main.make_pane()
        self.addWidget(pane)
        self.panes.append(pane)
        if not pane.navigate(location):
            pane.navigate(os.path.expanduser("~"))
        if len(self.panes) == 2:
            self.setSizes([1, 1])
        return pane

    def remove_second(self) -> None:
        if len(self.panes) < 2:
            return
        keep = self.active
        drop = next(p for p in self.panes if p is not keep)
        self.panes.remove(drop)
        drop.setParent(None)
        drop.deleteLater()
        self.active = keep

    def other(self) -> FilePane | None:
        return next((p for p in self.panes if p is not self.active), None)


class MainWindow(QMainWindow):
    devices_changed = pyqtSignal(list, list)

    def __init__(self, cfg, paths: list[str] | None = None):
        super().__init__()
        self.cfg = cfg
        self.keymap = Keymap(cfg.keybindings)
        for w in self.keymap.warnings + cfg.warnings:
            log.warning(w)
        self.invoker = _Invoker()
        self.thumbs = ThumbnailManager(cfg.thumbnail_max_mb, self)
        self.apps = AppRegistry()
        self.jobs = JobManager(self)
        self.jobs.conflict.connect(self._on_conflict)
        self.jobs.finished.connect(self._on_job_finished)
        self.undo_stack: list[fileops.UndoRecord] = []
        self.undo_db = history.PersistentUndoDB()
        self.time_travel = history.TimeTravelStore(cfg.history_max_mb, cfg.history_max_snapshots)
        self.backend = None
        self.backend_error = ""
        self.searches: dict[int, SearchView] = {}
        self.release = None
        self._sandbox_procs: list[tuple] = []

        # Async clipboard cache so right-click context menus open in 0ms
        self._clip_files_cache: list[str] = []
        self._clip_cut_cache: bool = False
        self._clip_has_data_cache: bool = False
        self._clip_dirty: bool = True
        self._clip_refresh_timer = QTimer(self)
        self._clip_refresh_timer.setSingleShot(True)
        self._clip_refresh_timer.setInterval(25)
        self._clip_refresh_timer.timeout.connect(self._refresh_clipboard_cache)
        cb = QApplication.clipboard()
        if cb is not None:
            cb.dataChanged.connect(self._on_clipboard_changed)

        self.setWindowTitle(APP_NAME)
        self.setWindowIcon(app_icon())
        self.resize(1280, 800)
        self.setAcceptDrops(False)
        if theme_mod.is_dark(cfg.theme):
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

        # ---- layout: [banner] / sidebar | tabs | info / [timeline] / [terminal]
        central = QWidget()
        central.setObjectName("AetherRoot")
        vl = QVBoxLayout(central)
        vl.setContentsMargins(0, 0, 0, 0)
        vl.setSpacing(0)
        self.banner = QFrame()
        self.banner.setObjectName("Banner")
        bl = QHBoxLayout(self.banner)
        bl.setContentsMargins(10, 4, 6, 4)
        self.banner_text = QLabel()
        self.banner_text.setWordWrap(True)
        bl.addWidget(self.banner_text, 1)
        self.banner_btn = QPushButton()
        bl.addWidget(self.banner_btn)
        close = QToolButton()
        close.setAutoRaise(True)
        close.setIcon(icon("dialog-close") if not icon("dialog-close").isNull() else icon("dialog-cancel"))
        close.clicked.connect(self.banner.hide)
        bl.addWidget(close)
        self.banner.hide()
        vl.addWidget(self.banner)

        self.split = QSplitter(Qt.Orientation.Horizontal)
        self.split.setChildrenCollapsible(False)
        self.sidebar = SidebarPanel(cfg)
        self.sidebar.clipboard_enabled = cfg.content_search_enabled and cfg.enable_clipboard_watcher
        self.sidebar.mode_selected.connect(self._on_sidebar_mode)
        self.sidebar.navigate.connect(lambda p: (self.sidebar.set_active_mode("files"), self.pane.navigate(p)))
        self.sidebar.navigate_new_tab.connect(self.new_tab)
        self.sidebar.open_device.connect(self.open_device)
        self.sidebar.eject_device.connect(self.eject_device)
        self.sidebar.device_menu.connect(self._device_menu)
        self.sidebar.bookmark_menu.connect(self._bookmark_menu)
        self.sidebar.trash_menu.connect(self._trash_menu)
        self.sidebar.show_clipboard.connect(self.show_clipboard)
        self.sidebar.bookmarks_reordered.connect(self._set_bookmarks)
        self.sidebar.drop_on_place.connect(lambda paths, target: self._drop(paths, target, "ask"))
        self.split.addWidget(self.sidebar)

        self.tabs = QTabWidget()
        self.tabs.setDocumentMode(True)
        self.tabs.setTabsClosable(True)
        self.tabs.setMovable(True)
        self.tabs.setElideMode(Qt.TextElideMode.ElideMiddle)
        self.tabs.tabCloseRequested.connect(self.close_tab)
        self.tabs.currentChanged.connect(self._tab_changed)
        self.tabs.tabBar().tabBarDoubleClicked.connect(lambda i: self.new_tab() if i < 0 else None)
        self.tabs.tabBar().setAutoHide(True)
        self.split.addWidget(self.tabs)

        self.info = InfoPanel(cfg)
        self.split.addWidget(self.info)
        self.split.setStretchFactor(1, 1)
        self.split.setSizes([230, 880, 320])
        self.info.setVisible(cfg.show_info_panel)
        vl.addWidget(self.split, 1)

        self.timeline = TimelineBar(self.time_travel, self)
        self.timeline.restored_dir.connect(lambda _d: self.refresh())
        self.timeline.message.connect(self.show_message)
        self.timeline.hide()
        vl.addWidget(self.timeline)

        self.terminal = TerminalDrawer(self)
        self.terminal.directory_changed.connect(self._on_terminal_cd)
        vl.addWidget(self.terminal)

        self.setCentralWidget(central)

        # ---- status bar
        self.status_msg = QLabel()
        self.statusBar().addWidget(self.status_msg, 1)
        self.git_label = QLabel()
        self.git_label.setObjectName("GitBadge")
        self.statusBar().addPermanentWidget(self.git_label)
        self.jobs_widget = JobsIndicator(self.jobs)
        self.statusBar().addPermanentWidget(self.jobs_widget)
        self.index_label = QLabel()
        self.index_label.setObjectName("Hint")
        self.statusBar().addPermanentWidget(self.index_label)
        self._msg_timer = QTimer(self)
        self._msg_timer.setSingleShot(True)
        self._msg_timer.timeout.connect(lambda: self.status_msg.setText(""))

        # ---- actions, menus, toolbar
        self.actions_by_id: dict[str, QAction] = {}
        self._build_actions()
        self._build_menus()
        self._build_toolbar()
        self.apply_keymap()

        # Restore persisted undo button state across reboots
        latest_undo = self.undo_db.peek_latest()
        if latest_undo is not None:
            self.actions_by_id["edit.undo"].setText(f"Undo {latest_undo.label}")
            self.actions_by_id["edit.undo"].setEnabled(True)

        # ---- floating command bar overlay
        self.launcher = FloatingLauncher(
            cfg,
            lambda: self.backend,
            lambda: list(self.actions_by_id.values()),
            self._launcher_places,
            self,
        )
        self.launcher.open_file_requested.connect(lambda p, line: self.open_paths([p], line))
        self.launcher.navigate_requested.connect(lambda p: self.pane.navigate(p))
        self.launcher.copied_clipboard.connect(self.show_message)

        # ---- live theme.qss hot-reload watcher
        self.theme_watcher = theme_mod.ThemeWatcher(self)
        self.theme_watcher.qss_changed.connect(self._on_qss_reloaded)
        self.theme_watcher.config_changed.connect(self._on_config_reloaded)
        self.theme_watcher.start()

        # ---- tabs / session
        restored = False
        if not paths and cfg.restore_session:
            restored = self._restore_session()
        if not restored:
            for p in (paths or [cfg.start_dir]):
                self.new_tab(p)
        if self.tabs.count() == 0:
            self.new_tab(os.path.expanduser("~"))

        # ---- devices
        self.devices_changed.connect(self._on_devices)
        self.monitor = devices.DeviceMonitor(lambda devs, added: self.devices_changed.emit(devs, added),
                                             show_internal=cfg.show_internal_partitions)
        self.monitor.start()

        # ---- content search backend + update check (both off the GUI thread)
        if cfg.content_search_enabled:
            self._connect_backend()
        self._status_timer = QTimer(self)
        self._status_timer.setInterval(2000)
        self._status_timer.timeout.connect(self._poll_index_status)
        self._status_timer.start()
        QTimer.singleShot(2500, self._maybe_check_updates)

        # ---- motion & eye candy (pure decoration: never allowed to break the window)
        self.motion = None
        try:
            from aether.ui.motion import MotionController
            self.motion = MotionController(self, cfg)
        except Exception:  # noqa: BLE001
            log.exception("motion engine disabled")

    # ================================================================== panes & tabs
    def make_pane(self) -> FilePane:
        pane = FilePane(self.cfg, self.thumbs)
        pane.location_changed.connect(lambda loc, p=pane: self._pane_location(p, loc))
        pane.open_file.connect(lambda path: self.open_paths([path]))
        pane.open_in_new_tab.connect(self.new_tab)
        pane.context_menu.connect(self._file_menu)
        pane.trash_context_menu.connect(lambda pos: self._trash_view_menu(pos))
        pane.drop_requested.connect(self._drop)
        pane.rename_requested.connect(self.do_rename)
        pane.focused.connect(self._pane_focused)
        pane.selection_changed.connect(lambda p=pane: self._selection_changed(p))
        pane.peek_requested.connect(self._on_peek_requested)
        pane.launcher_requested.connect(lambda: self.launcher.open_launcher())
        pane.git_status_changed.connect(self._on_git_status)
        pane.error.connect(self.show_message)
        return pane

    @property
    def page(self) -> TabPage:
        return self.tabs.currentWidget()

    @property
    def pane(self) -> FilePane:
        return self.page.active

    def new_tab(self, location: str | None = None, second: str | None = None) -> TabPage:
        location = location or (self.pane.cwd if self.tabs.count() else "") or os.path.expanduser("~")
        page = TabPage(self, os.path.expanduser(location), second)
        i = self.tabs.addTab(page, icon("folder"), page.active.title)
        self.tabs.setCurrentIndex(i)
        page.active.focus_view()
        return page

    def close_tab(self, index: int | None = None) -> None:
        if self.tabs.count() <= 1:
            self.close()
            return
        index = self.tabs.currentIndex() if index is None else index
        w = self.tabs.widget(index)
        self.tabs.removeTab(index)
        w.deleteLater()

    def _tab_changed(self, _i: int) -> None:
        if self.tabs.count():
            self._pane_focused(self.pane)

    def _pane_focused(self, pane: FilePane) -> None:
        page = self.page
        if page and pane in page.panes:
            page.active = pane
            self._sync_location(pane.location)
            self._selection_changed(pane)

    def _pane_location(self, pane: FilePane, loc: str) -> None:
        for i in range(self.tabs.count()):
            page = self.tabs.widget(i)
            if pane in page.panes and page.active is pane:
                self.tabs.setTabText(i, pane.title)
                self.tabs.setTabToolTip(i, loc)
                self.tabs.setTabIcon(i, icon("user-trash") if loc == TRASH else
                                     icon("edit-find") if loc.startswith(SEARCH) else icon("folder"))
        if self.tabs.count() and pane is self.pane:
            self._sync_location(loc)

    def _sync_location(self, loc: str) -> None:
        self.setWindowTitle(f"{self.pane.title} — {APP_NAME}")
        self.sidebar.select_target(loc)
        if not loc.startswith(SEARCH):
            self.sidebar.set_active_mode("files")
        a = self.actions_by_id
        a["go.back"].setEnabled(bool(self.pane.history))
        a["go.forward"].setEnabled(bool(self.pane.future))
        a["go.up"].setEnabled(loc not in ("/",))
        mode = self.pane.view_mode
        for m in ("icons", "compact", "details"):
            a[f"view.{m}"].setChecked(m == mode and not self.pane.canvas_mode)
        a["view.canvas"].setChecked(self.pane.canvas_mode)
        a["view.toggle_hidden"].setChecked(self.pane.show_hidden)
        a["view.split"].setChecked(len(self.page.panes) > 1)
        if self.pane.cwd:
            self.terminal.sync_to_directory(self.pane.cwd)
            if self.timeline.isVisible():
                self.timeline.set_directory(self.pane.cwd)
        if loc != self.pane.cwd:
            self.git_label.setText("")

    def _selection_changed(self, pane: FilePane) -> None:
        if self.tabs.count() and pane is self.pane and self.info.isVisible():
            self.info.show_paths(pane.selected_paths(), pane.cwd)

    def _on_peek_requested(self, paths: list[str]) -> None:
        if not self.info.isVisible():
            self.info.setVisible(True)
            self.actions_by_id["view.info_panel"].setChecked(True)
        self.info.show_paths(paths, self.pane.cwd, autoplay_video=True)

    def _on_git_status(self, info: git_radar.GitStatusInfo) -> None:
        if info.root and info.branch:
            dirty = f" *{info.dirty_count}" if info.dirty_count else ""
            self.git_label.setText(f" {info.branch}{dirty}")
            self.git_label.setToolTip(f"Git repository: {info.root}")
        else:
            self.git_label.setText("")
            self.git_label.setToolTip("")

    def _on_terminal_cd(self, new_dir: str) -> None:
        if self.tabs.count() and new_dir and new_dir != self.pane.cwd:
            self.pane.navigate(new_dir)

    def _on_sidebar_mode(self, mode: str) -> None:
        if mode == "files":
            if self.pane.location.startswith(SEARCH):
                self.pane.back()
            return
        if mode == "clipboard":
            self.show_clipboard()
            return
        if mode == "actions":
            self.launcher.open_launcher(">", mode="actions")
            return
        root = self.pane.cwd or os.path.expanduser("~")
        sv = self._search_view(self.pane)
        self.pane.navigate(SEARCH + root)
        sv.start(root, content=True, category=mode)

    # ================================================================== actions
    def _build_actions(self) -> None:
        h = {
            "file.new_window": self.new_window, "file.new_tab": lambda: self.new_tab(),
            "file.close_tab": lambda: self.close_tab(), "file.new_folder": self.new_folder,
            "file.new_file": lambda: self.new_file(), "file.open": self.open_selected,
            "file.open_with": self.open_with, "file.open_new_tab": self.open_selected_in_tabs,
            "file.terminal": self.open_terminal, "file.rename": self.rename_selected,
            "file.trash": self.trash_selected, "file.delete": self.delete_selected,
            "file.duplicate": self.duplicate_selected, "file.symlink": self.link_selected,
            "file.compress": self.compress_selected, "file.extract_here": lambda: self.extract_selected(False),
            "file.extract_to": lambda: self.extract_selected(True), "file.detonate": self.detonate_selected,
            "file.properties": self.properties,
            "file.quit": self.close,
            "edit.undo": self.undo, "edit.cut": lambda: self.copy_selected(cut=True),
            "edit.copy": lambda: self.copy_selected(cut=False), "edit.paste": self.paste,
            "edit.copy_path": self.copy_path, "edit.select_all": lambda: self.pane.select_all(),
            "edit.invert_selection": lambda: self.pane.invert_selection(),
            "edit.filter": lambda: self.pane.show_filter(), "edit.find": lambda: self.start_search(False),
            "edit.content_search": lambda: self.start_search(True),
            "edit.copy_to_other": lambda: self.transfer_to_other(False),
            "edit.move_to_other": lambda: self.transfer_to_other(True),
            "view.icons": lambda: self.set_view("icons"), "view.compact": lambda: self.set_view("compact"),
            "view.details": lambda: self.set_view("details"), "view.canvas": self.toggle_canvas,
            "view.zoom_in": lambda: self.pane.zoom(1),
            "view.zoom_out": lambda: self.pane.zoom(-1),
            "view.zoom_reset": lambda: self.pane.set_icon_size(self.cfg.icon_size),
            "view.toggle_hidden": self.toggle_hidden, "view.split": self.toggle_split,
            "view.sidebar": lambda: self.sidebar.setVisible(not self.sidebar.isVisible()),
            "view.info_panel": self.toggle_info,
            "view.terminal": lambda: self.terminal.toggle(self.pane.cwd),
            "view.timeline": self.toggle_timeline,
            "view.menubar": self.toggle_menubar,
            "view.refresh": self.refresh, "view.location": lambda: self.pane.crumb.start_editing(),
            "go.back": lambda: self.pane.back(), "go.forward": lambda: self.pane.forward(),
            "go.up": lambda: self.pane.up(), "go.home": lambda: self.pane.navigate(os.path.expanduser("~")),
            "go.trash": lambda: self.pane.navigate(TRASH), "go.root": lambda: self.pane.navigate("/"),
            "go.next_tab": lambda: self.tabs.setCurrentIndex((self.tabs.currentIndex() + 1) % self.tabs.count()),
            "go.prev_tab": lambda: self.tabs.setCurrentIndex((self.tabs.currentIndex() - 1) % self.tabs.count()),
            "go.other_pane": self.switch_pane, "go.bookmark_add": self.add_bookmark,
            "tools.palette": self.show_palette, "tools.clipboard": self.show_clipboard,
            "tools.reindex": self.reindex, "tools.settings": lambda: self.show_settings(),
            "tools.rice": self.open_rice_studio,
            "tools.keybindings": lambda: self.show_settings("Keyboard Shortcuts"),
            "help.updates": lambda: UpdateDialog(self.release, self).exec(),
            "help.about": lambda: AboutDialog(self).exec(),
        }
        checkable = {"view.icons", "view.compact", "view.details", "view.canvas", "view.toggle_hidden",
                     "view.split", "view.sidebar", "view.info_panel", "view.terminal", "view.timeline",
                     "view.menubar"}
        for a in ACTIONS:
            act = QAction(icon(a.icon), a.label, self)
            act.setCheckable(a.id in checkable)
            act.triggered.connect(lambda _=False, fn=h[a.id]: fn())
            act.setObjectName(a.id)
            if a.id in VIEW_SCOPED:
                # don't steal Del/Backspace/Ctrl+C... from text fields
                act.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
                self.tabs.addAction(act)
            else:
                self.addAction(act)
            self.actions_by_id[a.id] = act
        a = self.actions_by_id
        a["view.sidebar"].setChecked(True)
        a["view.info_panel"].setChecked(self.cfg.show_info_panel)
        a["view.menubar"].setChecked(self.cfg.show_menubar)

    def apply_keymap(self) -> None:
        for aid, act in self.actions_by_id.items():
            seqs = [QKeySequence(s) for s in self.keymap.get(aid)]
            act.setShortcuts(seqs)
            label = BY_ID[aid].label
            act.setToolTip(f"{label.rstrip('…')}  ({seqs[0].toString(QKeySequence.SequenceFormat.NativeText)})"
                           if seqs else label.rstrip("…"))

    def _build_menus(self) -> None:
        a = self.actions_by_id
        mb = self.menuBar()
        mb.clear()
        groups = {
            "&File": ["file.new_window", "file.new_tab", None, "file.new_folder", "file.new_file", None,
                      "file.open_with", "file.terminal", None, "file.rename", "file.duplicate", "file.symlink",
                      "file.compress", "file.extract_here", None, "file.trash", "file.delete", None,
                      "file.properties", None, "file.close_tab", "file.quit"],
            "&Edit": ["edit.undo", None, "edit.cut", "edit.copy", "edit.paste", "edit.copy_path", None,
                      "edit.select_all", "edit.invert_selection", None, "edit.filter", "edit.find",
                      "edit.content_search", None, "edit.copy_to_other", "edit.move_to_other"],
            "&View": ["view.icons", "view.compact", "view.details", "view.canvas", None, "view.zoom_in",
                      "view.zoom_out", "view.zoom_reset", None, "view.toggle_hidden", None, "view.split",
                      "view.sidebar", "view.info_panel", "view.terminal", "view.timeline", "view.menubar",
                      None, "view.refresh", "view.location"],
            "&Go": ["go.back", "go.forward", "go.up", "go.home", "go.root", "go.trash", None, "go.next_tab",
                    "go.prev_tab", "go.other_pane", None, "go.bookmark_add"],
            "&Tools": ["tools.palette", "tools.clipboard", "tools.reindex", None, "tools.rice",
                       "tools.keybindings", "tools.settings"],
            "&Help": ["help.updates", None, "help.about"],
        }
        self.app_menu = QMenu(self)   # the same menus, for the toolbar button when the menubar is hidden
        for title, ids in groups.items():
            m = mb.addMenu(title)
            sub = self.app_menu.addMenu(title.replace("&", ""))
            for aid in ids:
                if aid is None:
                    m.addSeparator()
                    sub.addSeparator()
                else:
                    m.addAction(a[aid])
                    sub.addAction(a[aid])
        mb.setVisible(self.cfg.show_menubar)

    def _build_toolbar(self) -> None:
        a = self.actions_by_id
        tb = QToolBar("Navigation")
        tb.setObjectName("main-toolbar")
        tb.setMovable(False)
        tb.setIconSize(QSize(18, 18))
        tb.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        for aid in ("go.back", "go.forward", "go.up", "go.home"):
            tb.addAction(a[aid])
        tb.addSeparator()
        tb.addAction(a["file.new_folder"])
        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        tb.addWidget(spacer)
        for aid in ("view.icons", "view.compact", "view.details", "view.canvas"):
            tb.addAction(a[aid])
        tb.addSeparator()
        tb.addAction(a["view.split"])
        tb.addAction(a["view.info_panel"])
        tb.addAction(a["view.terminal"])
        tb.addAction(a["view.timeline"])
        tb.addAction(a["edit.find"])
        self.menu_btn = QToolButton()
        self.menu_btn.setIcon(icon("application-menu") if not icon("application-menu").isNull()
                              else icon("open-menu-symbolic"))
        if self.menu_btn.icon().isNull():
            self.menu_btn.setText("☰")
        self.menu_btn.setToolTip("Menu")
        self.menu_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.menu_btn.setMenu(self.app_menu)
        self.menu_btn_action = tb.addWidget(self.menu_btn)
        self.menu_btn_action.setVisible(not self.cfg.show_menubar)
        self.addToolBar(tb)
        self.toolbar = tb

    # ================================================================== messages
    def show_message(self, text: str, seconds: float = 6.0) -> None:
        self.status_msg.setText(text)
        self._msg_timer.start(int(seconds * 1000))

    def show_banner(self, text: str, button: str = "", callback=None) -> None:
        self.banner_text.setText(text)
        try:
            self.banner_btn.clicked.disconnect()
        except TypeError:
            pass
        self.banner_btn.setVisible(bool(button))
        if button:
            self.banner_btn.setText(button)
            self.banner_btn.clicked.connect(lambda: (self.banner.hide(), callback and callback()))
        self.banner.show()

    def error(self, title: str, text: str) -> None:
        QMessageBox.warning(self, title, text)

    def run_bg(self, fn, done=None) -> None:
        """Run ``fn()`` in a thread, then ``done(result, error)`` on the GUI thread."""
        def work():
            try:
                res, err = fn(), None
            except Exception as exc:  # noqa: BLE001
                res, err = None, exc
            if done is not None:
                self.invoker.call.emit(lambda: done(res, err))
        threading.Thread(target=work, daemon=True).start()

    # ================================================================== opening
    def selection(self) -> list[str]:
        return self.pane.selected_paths()

    def open_selected(self) -> None:
        paths = self.selection()
        if len(paths) == 1 and (os.path.isdir(paths[0]) or archives.is_browsable_archive(paths[0])
                                or archives.parse_archive_uri(paths[0]) is not None):
            if archives.parse_archive_uri(paths[0]) is not None:
                idx = self.pane.model.index_for(paths[0])
                if not self.pane.model.is_dir(idx):
                    self.open_paths(paths)
                    return
            self.pane.navigate(paths[0])
            return
        dirs = [p for p in paths if os.path.isdir(p)]
        for d in dirs:
            self.new_tab(d)
        self.open_paths([p for p in paths if not os.path.isdir(p)])

    def open_selected_in_tabs(self) -> None:
        for p in self.selection():
            if os.path.isdir(p):
                self.new_tab(p)

    def open_paths(self, paths: list[str], line: int = 0) -> None:
        if not paths:
            return
        groups: dict[str, list[str]] = {}
        for p in paths:
            parsed = archives.parse_archive_uri(p)
            if parsed is not None:
                arc, inner = parsed
                if inner:
                    try:
                        extracted = archives.extract_member_temp(arc, inner)
                        if extracted and os.path.isfile(extracted):
                            groups.setdefault(mime_of(extracted).name(), []).append(extracted)
                        elif extracted and os.path.isdir(extracted):
                            self.pane.navigate(p)
                    except Exception as exc:  # noqa: BLE001
                        self.error("Archive Preview", str(exc))
                else:
                    self.pane.navigate(p)
                continue
            if os.path.isdir(p):
                self.new_tab(p)
                continue
            if archives.is_browsable_archive(p) and len(paths) == 1:
                self.pane.navigate(archives.make_archive_uri(p, ""))
                continue
            groups.setdefault(mime_of(p).name(), []).append(p)
        for mime, files in groups.items():
            m = mime_of(files[0])
            if mime in EXECUTABLE_MIMES and os.access(files[0], os.X_OK):
                ans = QMessageBox.question(self, "Run Program?",
                                           f"“{os.path.basename(files[0])}” is a program. Do you want to run it?")
                if ans == QMessageBox.StandardButton.Yes:
                    try:
                        actions.spawn_detached([files[0]], cwd=os.path.dirname(files[0]))
                    except actions.LaunchError as exc:
                        self.error("Run Program", str(exc))
                continue
            if line and m.inherits("text/plain"):
                try:
                    actions.open_file(self.cfg, files[0], line)
                    continue
                except actions.LaunchError:
                    pass
            app = self.apps.default_for([mime, *m.allAncestors()])
            if app is None:
                if archives.is_archive(files[0]):
                    self.extract_paths(files, ask_dest=False)
                    continue
                self.open_with(files)
                continue
            try:
                launch(app, files, actions.find_terminal(self.cfg.terminal), os.path.dirname(files[0]))
                self.show_message(f"Opening with {app.name}…", 3)
            except (OSError, FileNotFoundError) as exc:
                self.error("Open", f"Could not start {app.name}: {exc}")

    def open_with(self, paths: list[str] | None = None) -> None:
        paths = paths or [p for p in self.selection() if not os.path.isdir(p)] or self.selection()
        if not paths:
            return
        dlg = OpenWithDialog(self.apps, paths, self)
        if dlg.exec() != OpenWithDialog.DialogCode.Accepted:
            return
        app, cmd = dlg.chosen()
        try:
            if cmd:
                launch_command(cmd, paths, os.path.dirname(paths[0]))
            elif app is not None:
                launch(app, paths, actions.find_terminal(self.cfg.terminal), os.path.dirname(paths[0]))
                if dlg.remember.isChecked():
                    self.apps.set_default(app, dlg.mime.name())
                    self.apps.reload()
        except (OSError, ValueError) as exc:
            self.error("Open With", str(exc))

    def _open_with_app(self, app, paths: list[str]) -> None:
        try:
            launch(app, paths, actions.find_terminal(self.cfg.terminal), os.path.dirname(paths[0]))
        except OSError as exc:
            self.error("Open With", str(exc))

    def open_terminal(self, folder: str | None = None) -> None:
        folder = folder or next((p for p in self.selection() if os.path.isdir(p)), None) or self.pane.cwd
        folder = folder or os.path.expanduser("~")
        if self.cfg.terminal and len(shlex.split(self.cfg.terminal)) > 1:
            argv = shlex.split(self.cfg.terminal)
        else:
            term = actions.find_terminal(self.cfg.terminal)
            argv = [term[0]] if term else []
        if not argv:
            self.error("Terminal", "No terminal emulator found. Set one in Settings → General.")
            return
        try:
            actions.spawn_detached(argv, cwd=folder)
        except actions.LaunchError as exc:
            self.error("Terminal", str(exc))

    def new_window(self) -> None:
        launcher = os.path.expanduser("~/.local/bin/aether")
        cwd = self.pane.cwd or os.path.expanduser("~")
        argv = [launcher, cwd] if os.access(launcher, os.X_OK) else [sys.executable, "-m", "aether", cwd]
        env = dict(os.environ)
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        env["PYTHONPATH"] = root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        subprocess.Popen(argv, env=env, start_new_session=True, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # ================================================================== create / rename
    def _require_dir(self) -> str:
        cwd = self.pane.cwd
        if not cwd:
            self.show_message("Not possible here")
        elif not os.access(cwd, os.W_OK):
            self.show_message("You do not have permission to change this folder")
            return ""
        return cwd

    def new_folder(self) -> None:
        cwd = self._require_dir()
        if not cwd:
            return
        dlg = NameDialog("New Folder", "Folder name (use “/” to create nested folders):", cwd,
                         fileops.unique_name(cwd, "New Folder"), select_stem=False, parent=self)
        if dlg.exec() != NameDialog.DialogCode.Accepted:
            return
        try:
            path, rec = fileops.make_dir(cwd, dlg.value())
        except (OSError, ValueError) as exc:
            self.error("New Folder", str(exc))
            return
        self._push_undo(rec)
        top = os.path.join(cwd, dlg.value().split("/")[0])
        self.pane.select_after_change([top if top != path else path])

    def new_file(self, template: str | None = None) -> None:
        cwd = self._require_dir()
        if not cwd:
            return
        default = os.path.basename(template) if template else "Untitled.txt"
        dlg = NameDialog("New File", "File name:", cwd, fileops.unique_name(cwd, default), parent=self)
        if dlg.exec() != NameDialog.DialogCode.Accepted:
            return
        try:
            path, rec = fileops.make_file(cwd, dlg.value(), template)
        except (OSError, ValueError) as exc:
            self.error("New File", str(exc))
            return
        self._push_undo(rec)
        self.pane.select_after_change([path])

    def templates(self) -> list[str]:
        d = os.path.expanduser("~/Templates")
        try:
            return sorted(os.path.join(d, f) for f in os.listdir(d) if os.path.isfile(os.path.join(d, f)))
        except OSError:
            return []

    def _confirm_import_radar(self, paths: list[str], verb: str = "move/rename") -> bool:
        hits = git_radar.find_importers(paths)
        if not hits:
            return True
        preview = "\n".join(
            f"  • {os.path.basename(h.importer)}:{h.line}  ({h.statement})"
            for h in hits[:8]
        )
        more = f"\n  … and {len(hits) - 8} more references" if len(hits) > 8 else ""
        ans = QMessageBox.warning(
            self,
            "Import Radar Warning",
            f"Other scripts import the file(s) you are about to {verb}:\n\n{preview}{more}\n\nProceed anyway?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return ans == QMessageBox.StandardButton.Yes

    def rename_selected(self) -> None:
        paths = self.selection()
        if not paths or not self.pane.cwd:
            return
        if not self._confirm_import_radar(paths, "rename"):
            return
        if len(paths) == 1:
            if not self.pane.start_rename():
                self._rename_dialog(paths[0])
            return
        names = [os.path.basename(p) for p in paths]
        dlg = BatchRenameDialog(self.pane.cwd, names, self)
        if dlg.exec() == BatchRenameDialog.DialogCode.Accepted and dlg.pairs:
            rec, errors = fileops.apply_batch_rename(self.pane.cwd, dlg.pairs)
            self._push_undo(rec)
            if errors:
                self.error("Rename", "\n".join(errors[:15]))
            self.pane.select_after_change([b for _a, b in rec.pairs])

    def _rename_dialog(self, path: str) -> None:
        name = os.path.basename(path)
        dlg = NameDialog("Rename", "New name:", os.path.dirname(path), name, allow_existing=name, parent=self)
        if dlg.exec() == NameDialog.DialogCode.Accepted:
            self.do_rename(path, dlg.value())

    def do_rename(self, path: str, new_name: str) -> None:
        if new_name == os.path.basename(path):
            return
        if not self._confirm_import_radar([path], "rename"):
            return
        try:
            target, rec = fileops.rename(path, new_name)
        except (OSError, ValueError) as exc:
            self.error("Rename", str(exc))
            return
        self._push_undo(rec)
        self.pane.select_after_change([target])

    def duplicate_selected(self) -> None:
        paths = self.selection()
        if paths and self.pane.cwd:
            self.jobs.start(fileops.TransferJob(paths, self.pane.cwd, move=False))

    def link_selected(self) -> None:
        paths = self.selection()
        if not paths or not self.pane.cwd:
            return
        made, rec, errors = fileops.make_links(paths, self.pane.cwd)
        if made:
            self._push_undo(rec)
            self.pane.select_after_change(made)
        if errors:
            self.error("Create Link", "\n".join(errors))

    # ================================================================== trash / delete
    def trash_selected(self) -> None:
        if self.pane.location == TRASH:
            self.delete_trash_items()
            return
        paths = self.selection()
        if not paths:
            return
        if self.cfg.confirm_trash:
            what = f"“{os.path.basename(paths[0])}”" if len(paths) == 1 else f"{len(paths)} items"
            if QMessageBox.question(self, "Move to Trash", f"Move {what} to the Trash?") != \
                    QMessageBox.StandardButton.Yes:
                return
        self.jobs.start(fileops.TrashJob(paths))

    def delete_selected(self) -> None:
        if self.pane.location == TRASH:
            self.delete_trash_items()
            return
        paths = self.selection()
        if not paths:
            return
        if self.cfg.confirm_delete:
            what = f"“{os.path.basename(paths[0])}”" if len(paths) == 1 else f"these {len(paths)} items"
            box = QMessageBox(QMessageBox.Icon.Warning, "Delete Permanently",
                              f"Permanently delete {what}?", parent=self)
            box.setInformativeText("This cannot be undone.")
            delete = box.addButton("Delete", QMessageBox.ButtonRole.DestructiveRole)
            box.addButton(QMessageBox.StandardButton.Cancel)
            box.exec()
            if box.clickedButton() is not delete:
                return
        self.jobs.start(fileops.DeleteJob(paths))

    def delete_trash_items(self) -> None:
        items = self.pane.trash_view.selected_items()
        if not items:
            return
        if QMessageBox.question(self, "Delete Permanently",
                                f"Permanently delete {len(items)} item{'s' if len(items) != 1 else ''} "
                                "from the Trash? This cannot be undone.") != QMessageBox.StandardButton.Yes:
            return

        def work(job):
            job.total_items = len(items)
            for it in items:
                job.check()
                try:
                    trash.delete_item(it)
                except OSError as exc:
                    job.errors.append(f"{it.name}: {exc.strerror or exc}")
                job.done_items += 1
        self.jobs.start(fileops.CallableJob("Delete from Trash", work, "trash"))

    def restore_trash_items(self) -> None:
        items = self.pane.trash_view.selected_items()
        errors, restored = [], []
        for it in items:
            try:
                restored.append(trash.restore_item(it))
            except (OSError, trash.TrashError) as exc:
                errors.append(f"{it.name}: {exc}")
        self._after_trash_change()
        if restored:
            self.show_message(f"Restored {len(restored)} item{'s' if len(restored) != 1 else ''}")
        if errors:
            self.error("Restore", "\n".join(errors[:15]))

    def empty_trash(self) -> None:
        n = trash.count()
        if not n:
            self.show_message("The Trash is already empty")
            return
        if QMessageBox.question(self, "Empty Trash", f"Permanently delete all {n} items in the Trash?") != \
                QMessageBox.StandardButton.Yes:
            return
        self.jobs.start(fileops.CallableJob("Empty Trash", lambda job: job.errors.extend(trash.empty(
            job.cancel_event)), "trash"))

    def _after_trash_change(self) -> None:
        self.sidebar.rebuild()
        for p in self._all_panes():
            if p.location == TRASH:
                p.refresh()

    # ================================================================== clipboard
    def _on_clipboard_changed(self) -> None:
        self._clip_dirty = True
        self._clip_refresh_timer.start()

    def _refresh_clipboard_cache(self) -> None:
        try:
            files, cut = self._inspect_clipboard_files()
            md = QApplication.clipboard().mimeData()
            self._clip_files_cache = files
            self._clip_cut_cache = cut
            self._clip_has_data_cache = md is not None and (
                bool(files) or md.hasText() or md.hasImage() or md.hasUrls()
            )
        except Exception:  # noqa: BLE001
            self._clip_files_cache = []
            self._clip_cut_cache = False
            self._clip_has_data_cache = False
        self._clip_dirty = False

    def copy_selected(self, cut: bool) -> None:
        paths = self.selection()
        if not paths or self.pane.location == TRASH:
            return
        md = QMimeData()
        urls = [QUrl.fromLocalFile(p) for p in paths]
        md.setUrls(urls)
        md.setText("\n".join(paths))
        gnome = ("cut" if cut else "copy") + "\n" + "\n".join(u.toString() for u in urls)
        md.setData("x-special/gnome-copied-files", QByteArray(gnome.encode()))
        md.setData("application/x-kde-cutselection", QByteArray(b"1" if cut else b"0"))
        self._clip_files_cache = list(paths)
        self._clip_cut_cache = cut
        self._clip_has_data_cache = True
        self._clip_dirty = False
        QApplication.clipboard().setMimeData(md)
        if self.backend is not None:
            try:
                self.backend.skip_clipboard(md.text())
            except Exception:  # noqa: BLE001
                pass
        n = len(paths)
        self.show_message(f"{'Cut' if cut else 'Copied'} {n} item{'s' if n != 1 else ''}"
                          + (" — paste to move" if cut else ""), 4)

    def _inspect_clipboard_files(self) -> tuple[list[str], bool]:
        cb = QApplication.clipboard()
        if cb is None:
            return [], False
        md = cb.mimeData()
        if md is None:
            return [], False
        cut = False
        if md.hasFormat("x-special/gnome-copied-files"):
            raw = bytes(md.data("x-special/gnome-copied-files")).decode("utf-8", "replace").splitlines()
            cut = bool(raw) and raw[0].strip() == "cut"
            paths = [QUrl(u).toLocalFile() for u in raw[1:] if u.startswith("file:")]
            return [p for p in paths if p], cut
        if md.hasFormat("application/x-kde-cutselection"):
            cut = bytes(md.data("application/x-kde-cutselection")).strip() == b"1"
        if md.hasUrls():
            return [u.toLocalFile() for u in md.urls() if u.isLocalFile()], cut
        if md.hasText():
            lines = [ln.strip() for ln in md.text().splitlines() if ln.strip()]
            if lines and all(os.path.isabs(ln) and os.path.exists(ln) for ln in lines):
                return lines, False
        return [], False

    def _clipboard_files(self, cached_only: bool = False) -> tuple[list[str], bool]:
        if cached_only:
            if self._clip_dirty:
                self._clip_refresh_timer.start()
            return list(self._clip_files_cache), self._clip_cut_cache
        files, cut = self._inspect_clipboard_files()
        self._clip_files_cache = list(files)
        self._clip_cut_cache = cut
        self._clip_dirty = False
        return files, cut

    def paste(self, target: str | None = None) -> None:
        dest = target or self.pane.cwd
        if not dest:
            return
        paths, cut = self._clipboard_files()
        if not paths:
            md = QApplication.clipboard().mimeData()
            if md is not None and (md.hasText() or md.hasImage()):
                self._paste_as_file(dest, md)
            else:
                self.show_message("Nothing to paste")
            return
        self.jobs.start(fileops.TransferJob(paths, dest, move=cut))
        if cut:
            QApplication.clipboard().clear()

    def _paste_as_file(self, dest: str, md) -> None:
        """Pasting text or an image (e.g. a screenshot) creates a file, like Dolphin does."""
        try:
            if md.hasImage():
                path = os.path.join(dest, fileops.unique_name(dest, "Pasted Image.png"))
                img = QApplication.clipboard().image()
                if not img.save(path, "PNG"):
                    raise OSError("could not write the image")
            else:
                path = os.path.join(dest, fileops.unique_name(dest, "Pasted Text.txt"))
                with open(path, "x", encoding="utf-8") as fh:
                    fh.write(md.text())
        except OSError as exc:
            self.error("Paste", str(exc))
            return
        self._push_undo(fileops.UndoRecord(f"Paste {os.path.basename(path)}", "create", created=[path]))
        self.pane.select_after_change([path])

    def copy_path(self) -> None:
        paths = self.selection() or ([self.pane.cwd] if self.pane.cwd else [])
        if paths:
            QApplication.clipboard().setText("\n".join(paths))
            self.show_message("Location copied", 3)

    # ================================================================== transfers
    def _drop(self, paths: list[str], target: str, action: str) -> None:
        if target == TRASH:
            self.jobs.start(fileops.TrashJob(paths))
            return
        if not os.path.isdir(target):
            return
        paths = [p for p in paths if os.path.abspath(p) != os.path.abspath(target)]
        if not paths:
            return
        if action == "ask":
            m = QMenu(self)
            mv = m.addAction(icon("go-jump"), "Move Here")
            cp = m.addAction(icon("edit-copy"), "Copy Here")
            ln = m.addAction(icon("insert-link"), "Link Here")
            m.addSeparator()
            m.addAction(icon("dialog-cancel"), "Cancel")
            from PyQt6.QtGui import QCursor
            chosen = m.exec(QCursor.pos())
            action = {mv: "move", cp: "copy", ln: "link"}.get(chosen, "")
        if action == "link":
            made, rec, errors = fileops.make_links(paths, target)
            if made:
                self._push_undo(rec)
            if errors:
                self.error("Link", "\n".join(errors))
        elif action in ("move", "copy"):
            if action == "move" and not self._confirm_import_radar(paths, "move"):
                return
            self.jobs.start(fileops.TransferJob(paths, target, move=action == "move"))

    def transfer_to_other(self, move: bool) -> None:
        other = self.page.other()
        paths = self.selection()
        if not paths:
            return
        if move and not self._confirm_import_radar(paths, "move"):
            return
        if other is None or not other.cwd:
            dest = QFileDialog.getExistingDirectory(self, "Move To" if move else "Copy To", self.pane.cwd)
        else:
            dest = other.cwd
        if dest:
            self.jobs.start(fileops.TransferJob(paths, dest, move=move))

    def _on_conflict(self, job, req) -> None:
        ConflictDialog(req, self).exec()

    def _on_job_finished(self, job) -> None:
        msg, level = job.summary()
        if job.undo is not None and (job.undo.pairs or job.undo.created or job.undo.trash_records):
            self._push_undo(job.undo)
        if isinstance(job, fileops.TransferJob) and job.undo is not None:
            created = [b for _a, b in job.undo.pairs] + list(job.undo.created)
            for p in self._all_panes():
                mine = [c for c in created if os.path.dirname(c) == p.cwd]
                if mine:
                    p.select_after_change(mine)
        if job.kind == "trash" or isinstance(job, fileops.TrashJob):
            self._after_trash_change()
        if level == "error":
            if len(job.errors) > 1:
                self.error(job.label, "\n".join(job.errors[:20]) +
                           (f"\n… and {len(job.errors) - 20} more" if len(job.errors) > 20 else ""))
            else:
                self.error(job.label, job.errors[0])
        else:
            self.show_message(msg)

    def _all_panes(self) -> list[FilePane]:
        return [p for i in range(self.tabs.count()) for p in self.tabs.widget(i).panes]

    # ================================================================== undo
    def _push_undo(self, rec: fileops.UndoRecord) -> None:
        self.undo_stack.append(rec)
        del self.undo_stack[:-50]
        try:
            self.undo_db.push(rec)
        except Exception as exc:  # noqa: BLE001
            log.warning("could not persist undo entry: %s", exc)
        a = self.actions_by_id["edit.undo"]
        a.setText(f"Undo {rec.label}")
        a.setEnabled(True)

    def undo(self) -> None:
        pending = self.undo_db.list_pending(30)
        if not pending:
            if not self.undo_stack:
                self.show_message("Nothing to undo")
                return
            rec = self.undo_stack.pop()
            errors = fileops.undo(rec)
            if errors:
                self.error("Undo", "\n".join(errors[:15]))
            else:
                self.show_message(f"Undone: {rec.label}")
            return

        dlg = UndoPreviewDialog(self.undo_db, self.cfg.theme, self)
        if dlg.exec() != UndoPreviewDialog.DialogCode.Accepted or dlg.chosen is None:
            return
        entry = dlg.chosen
        rec = entry.record
        if rec.kind in ("copy", "create", "link") and rec.created:
            if QMessageBox.question(self, "Undo", f"Undo “{rec.label}”? The created items will be moved to "
                                                  "the Trash.") != QMessageBox.StandardButton.Yes:
                return
        errors = fileops.undo(rec)
        self.undo_db.mark_undone(entry.id)
        if self.undo_stack and self.undo_stack[-1].label == rec.label:
            self.undo_stack.pop()
        latest = self.undo_db.peek_latest()
        a = self.actions_by_id["edit.undo"]
        a.setText(f"Undo {latest.label}" if latest else "Undo")
        a.setEnabled(latest is not None)
        if rec.kind == "trash" or rec.trash_records:
            self._after_trash_change()
        if errors:
            self.error("Undo", "\n".join(errors[:15]))
        else:
            self.show_message(f"Undone: {rec.label}")
            if rec.pairs:
                self.pane.select_after_change([b for b, _a in rec.pairs])

    # ================================================================== archives
    def compress_selected(self) -> None:
        paths = self.selection()
        if not paths or not self.pane.cwd:
            return
        stem = os.path.basename(paths[0].rstrip(os.sep)) if len(paths) == 1 else "Archive"
        if len(paths) == 1 and not os.path.isdir(paths[0]) and "." in stem[1:]:
            stem = stem.rsplit(".", 1)[0]
        dlg = CompressDialog(self.pane.cwd, stem, archives.available_formats(), self)
        if dlg.exec() != CompressDialog.DialogCode.Accepted:
            return
        target = dlg.target()

        def work(job):
            archives.compress(paths, target, job)
            job.undo = fileops.UndoRecord(f"Compress to {os.path.basename(target)}", "create", created=[target])
            job.touched_dirs.add(os.path.dirname(target))
        self.jobs.start(fileops.CallableJob(f"Compressing {os.path.basename(target)}", work, "copy"))

    def extract_selected(self, ask_dest: bool) -> None:
        paths = [p for p in self.selection() if archives.is_archive(p)]
        if paths:
            self.extract_paths(paths, ask_dest)

    def extract_paths(self, paths: list[str], ask_dest: bool) -> None:
        dest = os.path.dirname(paths[0])
        if ask_dest or not os.access(dest, os.W_OK):
            dest = QFileDialog.getExistingDirectory(self, "Extract To", dest)
            if not dest:
                return

        def work(job):
            outs = []
            for p in paths:
                job.check()
                job.current = os.path.basename(p)
                outs.append(archives.extract(p, dest, job))
            job.undo = fileops.UndoRecord("Extract", "create", created=outs)
        self.jobs.start(fileops.CallableJob(f"Extracting {os.path.basename(paths[0])}"
                                            + (f" and {len(paths) - 1} more" if len(paths) > 1 else ""), work,
                                            "copy"))

    # ================================================================== view
    def set_view(self, mode: str) -> None:
        self.pane.set_view_mode(mode)
        self._sync_location(self.pane.location)

    def toggle_canvas(self) -> None:
        if not self.pane.cwd:
            self.actions_by_id["view.canvas"].setChecked(False)
            self.show_message("Spatial Canvas is available in local folders")
            return
        self.pane.set_canvas_mode(not self.pane.canvas_mode)
        self._sync_location(self.pane.location)

    def toggle_timeline(self) -> None:
        vis = not self.timeline.isVisible()
        self.timeline.setVisible(vis)
        self.actions_by_id["view.timeline"].setChecked(vis)
        if vis:
            self.timeline.set_directory(self.pane.cwd)

    def open_in_vscodium(self, paths: list[str] | None = None) -> None:
        targets = paths or self.selection() or ([self.pane.cwd] if self.pane.cwd else [])
        if not targets:
            return
        try:
            for p in targets[:5]:
                if os.path.isdir(p):
                    actions.open_in_codium(p)
                else:
                    actions.spawn_detached(actions.editor_argv(self.cfg, p), cwd=os.path.dirname(p))
            self.show_message(f"Opened in editor: {os.path.basename(targets[0])}", 3)
        except actions.LaunchError as exc:
            self.error("Open in VSCodium", str(exc))

    def detonate_selected(self) -> None:
        paths = self.selection()
        if paths:
            self.detonate_paths(paths)

    def detonate_paths(self, paths: list[str]) -> None:
        files = [p for p in paths if os.path.isfile(p)]
        if not files:
            self.show_message("Select a file, script, or AppImage to detonate in sandbox")
            return
        target = files[0]
        if not sandbox.bwrap_available():
            self.error("Isolated Sandbox", "Bubblewrap (bwrap) is not installed.")
            return
        self.show_message(f"Detonating {os.path.basename(target)} in ephemeral bwrap sandbox…", 5)

        def work():
            proc, run = sandbox.spawn_detonate(
                target,
                allow_network=bool(self.cfg.get("sandbox_network", False)),
                allow_gui=True,
            )
            try:
                out, _ = proc.communicate(timeout=120)
                code = proc.returncode
            except subprocess.TimeoutExpired:
                proc.kill()
                out, _ = proc.communicate()
                code = -1
            finally:
                run.cleanup()
            return code, out

        def done(res, err):
            if err is not None:
                self.error("Isolated Sandbox", str(err))
                return
            code, out = res
            msg = f"Sandbox exited ({code}) — ephemeral overlay destroyed"
            self.show_message(msg, 6)
            if out and out.strip():
                box = QMessageBox(QMessageBox.Icon.Information, "Sandbox Detonation Complete", msg, parent=self)
                box.setDetailedText(out[-8000:])
                box.exec()

        self.run_bg(work, done)

    def toggle_hidden(self) -> None:
        show = not self.pane.show_hidden
        for p in self._all_panes():
            p.set_show_hidden(show)
        self.cfg.values["show_hidden"] = show
        self._save_cfg()
        self.actions_by_id["view.toggle_hidden"].setChecked(show)

    def toggle_split(self) -> None:
        page = self.page
        if len(page.panes) > 1:
            page.remove_second()
        else:
            page.add_pane(self.pane.cwd or os.path.expanduser("~"))
        self._sync_location(self.pane.location)

    def switch_pane(self) -> None:
        other = self.page.other()
        if other is not None:
            self.page.active = other
            other.focus_view()
            self._pane_focused(other)

    def toggle_info(self) -> None:
        vis = not self.info.isVisible()
        self.info.setVisible(vis)
        self.actions_by_id["view.info_panel"].setChecked(vis)
        self.cfg.values["show_info_panel"] = vis
        self._save_cfg()
        if vis:
            self._selection_changed(self.pane)

    def toggle_menubar(self) -> None:
        vis = not self.menuBar().isVisible()
        self.menuBar().setVisible(vis)
        self.menu_btn_action.setVisible(not vis)
        self.actions_by_id["view.menubar"].setChecked(vis)
        self.cfg.values["show_menubar"] = vis
        self._save_cfg()
        if not vis:
            key = self.keymap.get("view.menubar")
            self.show_message(f"Menu bar hidden — press {key[0] if key else 'the menu button'} to show it again")

    def refresh(self) -> None:
        self.pane.refresh()
        self.monitor.refresh()
        self.sidebar.rebuild()

    def _save_cfg(self) -> None:
        try:
            self.cfg.save()
        except OSError as exc:
            log.warning("could not save config: %s", exc)

    # ================================================================== places
    def add_bookmark(self, path: str | None = None) -> None:
        path = path or next((p for p in self.selection() if os.path.isdir(p)), None) or self.pane.cwd
        if not path or path in self.cfg.bookmarks:
            return
        self._set_bookmarks([*self.cfg.bookmarks, path])
        self.show_message(f"Added “{os.path.basename(path) or path}” to Places")

    def _set_bookmarks(self, paths: list[str]) -> None:
        self.cfg.values["bookmarks"] = list(dict.fromkeys(paths))
        self._save_cfg()
        self.sidebar.rebuild()

    # ================================================================== devices
    def _on_devices(self, devs: list, added: list) -> None:
        self.sidebar.set_devices(devs)
        self.sidebar.select_target(self.pane.location)
        if not self.cfg.automount_removable:
            return
        for d in added:
            if d.kind in ("usb", "removable", "optical") and not d.mounted and not d.locked and d.fstype:
                self._mount(d, navigate=False, new_tab=self.cfg.open_on_automount, quiet=True)

    def open_device(self, dev, new_tab: bool = False) -> None:
        if dev.mounted:
            (self.new_tab if new_tab else self.pane.navigate)(dev.mountpoint)
            return
        if dev.locked:
            self.unlock_device(dev, new_tab)
            return
        self._mount(dev, navigate=not new_tab, new_tab=new_tab)

    def _mount(self, dev, navigate=True, new_tab=False, read_only=False, quiet=False) -> None:
        self.show_message(f"Mounting {dev.display_name}…", 30)
        pane = self.pane

        def done(mp, err):
            if err is not None:
                self.show_message("")
                if isinstance(err, devices.DeviceError) and err.can_retry_readonly and not read_only:
                    title = f"Cannot Open {dev.display_name}"
                    box = QMessageBox(QMessageBox.Icon.Warning, title, str(err), parent=self)
                    ro = box.addButton("Open Read-Only", QMessageBox.ButtonRole.AcceptRole)
                    box.addButton(QMessageBox.StandardButton.Cancel)
                    box.exec()
                    if box.clickedButton() is ro:
                        self._mount(dev, navigate, new_tab, read_only=True)
                elif not quiet:
                    self.error(f"Cannot Open {dev.display_name}", str(err))
                else:
                    self.show_message(f"{dev.display_name}: {err}")
                return
            self.show_message(f"{dev.display_name} mounted at {mp}" + (" (read-only)" if read_only else ""))
            self.monitor.refresh()
            if new_tab:
                self.new_tab(mp)
            elif navigate and mp:
                pane.navigate(mp)
        self.run_bg(lambda: devices.mount(dev, read_only), done)

    def unlock_device(self, dev, new_tab=False) -> None:
        dlg = PassphraseDialog(dev.display_name, self)
        if dlg.exec() != PassphraseDialog.DialogCode.Accepted:
            return
        pw = dlg.value()
        self.show_message(f"Unlocking {dev.display_name}…", 30)

        def done(clear, err):
            if err is not None:
                self.show_message("")
                self.error("Unlock", str(err))
                return
            self.show_message("Unlocked")

            def mount_clear():
                for _ in range(20):
                    devs = devices.list_devices(self.cfg.show_internal_partitions)
                    d = next((x for x in devs if x.path == clear or x.container == (dev.container or dev.path)
                              and not x.locked), None)
                    if d is not None:
                        return devices.mount(d) if not d.mounted else d.mountpoint
                    time.sleep(0.25)
                raise devices.DeviceError("The unlocked volume did not appear")
            self.run_bg(mount_clear, lambda mp, e: (self.error("Mount", str(e)) if e else
                                                    (self.monitor.refresh(),
                                                     self.new_tab(mp) if new_tab else self.pane.navigate(mp))))
        self.run_bg(lambda: devices.unlock(dev, pw), done)

    def _leave_mount(self, mountpoint: str | None) -> None:
        if not mountpoint:
            return
        for p in self._all_panes():
            if p.cwd == mountpoint or p.cwd.startswith(mountpoint.rstrip(os.sep) + os.sep):
                p.navigate(os.path.expanduser("~"))

    def unmount_device(self, dev) -> None:
        self._leave_mount(dev.mountpoint)
        self.run_bg(lambda: devices.unmount(dev),
                    lambda _r, e: self.error("Unmount", str(e)) if e else
                    (self.show_message(f"{dev.display_name} unmounted"), self.monitor.refresh()))

    def eject_device(self, dev) -> None:
        self._leave_mount(dev.mountpoint)
        self.show_message(f"Preparing {dev.display_name} for removal…", 30)
        devs = list(self.monitor.devices)

        def done(_r, e):
            if e:
                self.show_message("")
                self.error("Safely Remove", str(e))
            else:
                self.show_message(f"{dev.display_name} can be removed safely")
            self.monitor.refresh()
        self.run_bg(lambda: devices.eject(dev, devs) if dev.ejectable else devices.unmount(dev), done)

    def lock_device(self, dev) -> None:
        self._leave_mount(dev.mountpoint)

        def work():
            devices.unmount(dev)
            devices.lock(dev)
        self.run_bg(work, lambda _r, e: self.error("Lock", str(e)) if e else self.monitor.refresh())

    def _device_menu(self, dev, pos) -> None:
        m = QMenu(self)
        m.addAction(icon("document-open"), "Open", lambda: self.open_device(dev))
        m.addAction(icon("tab-new"), "Open in New Tab", lambda: self.open_device(dev, new_tab=True))
        m.addSeparator()
        if dev.kind != "network":
            if dev.locked:
                m.addAction(icon("unlock"), "Unlock…", lambda: self.unlock_device(dev))
            elif not dev.mounted:
                m.addAction(icon("media-mount"), "Mount", lambda: self._mount(dev, navigate=False))
                m.addAction(icon("media-mount"), "Mount Read-Only",
                            lambda: self._mount(dev, navigate=False, read_only=True))
            else:
                m.addAction(icon("media-eject"), "Unmount", lambda: self.unmount_device(dev))
            if dev.encrypted and not dev.locked:
                m.addAction(icon("lock"), "Lock", lambda: self.lock_device(dev))
            if dev.ejectable:
                m.addAction(icon("media-eject"), "Safely Remove", lambda: self.eject_device(dev))
        elif dev.mounted:
            m.addAction(icon("media-eject"), "Disconnect", lambda: self.unmount_device(dev))
        m.addSeparator()
        if dev.mountpoint:
            m.addAction(icon("utilities-terminal"), "Open Terminal Here", lambda: self.open_terminal(dev.mountpoint))
            m.addAction(icon("bookmark-new"), "Add to Places", lambda: self.add_bookmark(dev.mountpoint))
        m.addAction(icon("edit-copy"), "Copy Device Path", lambda: QApplication.clipboard().setText(dev.path))
        if dev.uuid:
            m.addAction(icon("edit-copy"), "Copy UUID", lambda: QApplication.clipboard().setText(dev.uuid))
        info = m.addAction(icon("documentinfo"), dev.description)
        if info is not None:
            info.setEnabled(False)
        m.exec(pos)

    def _bookmark_menu(self, path: str, pos) -> None:
        if not isinstance(path, str) or not path:
            return
        m = QMenu(self)
        m.addAction(icon("tab-new"), "Open in New Tab", lambda: self.new_tab(path))
        m.addAction(icon("utilities-terminal"), "Open Terminal Here", lambda: self.open_terminal(path))
        if path in self.cfg.bookmarks:
            m.addSeparator()
            m.addAction(icon("list-remove"), "Remove from Places",
                        lambda: self._set_bookmarks([b for b in self.cfg.bookmarks if b != path]))
        else:
            m.addAction(icon("bookmark-new"), "Add to Bookmarks", lambda: self.add_bookmark(path))
        m.addSeparator()
        m.addAction(icon("document-properties"), "Properties", lambda: PropertiesDialog([path], self).exec())
        m.exec(pos)

    def _trash_menu(self, pos) -> None:
        m = QMenu(self)
        m.addAction(icon("document-open"), "Open", lambda: self.pane.navigate(TRASH))
        e = m.addAction(icon("trash-empty"), "Empty Trash", self.empty_trash)
        if e is not None:
            e.setEnabled(trash.count() > 0)
        m.exec(pos)

    def _trash_view_menu(self, pos) -> None:
        m = QMenu(self)
        has = bool(self.pane.trash_view.selected_items())
        r = m.addAction(icon("edit-undo"), "Restore", self.restore_trash_items)
        d = m.addAction(icon("edit-delete"), "Delete Permanently", self.delete_trash_items)
        if r is not None:
            r.setEnabled(has)
        if d is not None:
            d.setEnabled(has)
        m.addSeparator()
        m.addAction(icon("trash-empty"), "Empty Trash", self.empty_trash)
        m.exec(pos)

    # ================================================================== file context menu
    def _file_menu(self, pos, paths: list[str], background: bool) -> None:
        a = self.actions_by_id
        m = QMenu(self)
        cwd = self.pane.cwd
        clip_files, _clip_cut = self._clipboard_files(cached_only=True)
        can_paste = bool(clip_files) or self._clip_has_data_cache

        if self.pane.is_archive_view:
            if paths and not background:
                m.addAction(icon("document-open"), "Preview / Open", self.open_selected)
                m.addAction(icon("archive-extract"), "Extract Selected To…",
                            lambda: self._extract_archive_members(paths))
                m.addAction(icon("edit-copy-path"), "Copy Path", self.copy_path)
            else:
                m.addAction(icon("go-up"), "Close Archive", self.pane.up)
            m.exec(pos)
            return

        if background or not paths:
            m.addAction(a["file.new_folder"])
            nf = m.addMenu(icon("document-new"), "New File")
            nf.addAction(icon("text-x-generic"), "Empty File…", lambda: self.new_file())
            tpl = self.templates()
            if tpl:
                nf.addSeparator()
                for t in tpl:
                    nf.addAction(icon(mime_of(t).iconName()), os.path.basename(t), lambda t=t: self.new_file(t))
            m.addSeparator()
            paste = m.addAction(icon("edit-paste"), "Paste", self.paste)
            if paste is not None:
                paste.setEnabled(can_paste)
            m.addAction(a["edit.select_all"])
            m.addSeparator()
            m.addAction(icon("utilities-terminal"), "Open in Terminal", lambda: self.open_terminal(cwd))
            m.addAction(icon("applications-development"), "Open in VSCodium",
                        lambda: self.open_in_vscodium([cwd] if cwd else []))
            vm = m.addMenu(icon("view-list-icons"), "View")
            for aid in ("view.icons", "view.compact", "view.details", "view.canvas", None, "view.toggle_hidden"):
                vm.addSeparator() if aid is None else vm.addAction(a[aid])
            if cwd and cwd not in self.cfg.bookmarks:
                m.addAction(icon("bookmark-new"), "Add to Places", lambda: self.add_bookmark(cwd))
            m.addSeparator()
            m.addAction(icon("document-properties"), "Properties",
                        lambda: PropertiesDialog([cwd], self).exec() if cwd else None)
            m.exec(pos)
            return

        single = len(paths) == 1
        dirs = [p for p in paths if os.path.isdir(p)]
        files = [p for p in paths if p not in dirs]
        m.addAction(icon("document-open"), "Open", self.open_selected)
        if files:
            mt = mime_of(files[0])
            apps = self.apps.for_mime([mt.name(), *mt.allAncestors()])
            ow = m.addMenu(icon("system-run"), "Open With")
            for app in apps[:12]:
                ic = icon(app.icon) if app.icon and not os.path.isabs(app.icon) else QIcon(app.icon or "")
                ow.addAction(ic, app.name, lambda app=app: self._open_with_app(app, files))
            if apps:
                ow.addSeparator()
            ow.addAction("Other Application…", lambda: self.open_with(files))
        m.addAction(icon("applications-development"), "Open in VSCodium", lambda: self.open_in_vscodium(paths))
        if files:
            det = m.addAction(icon("security-high"), "Open in Isolated Sandbox", lambda: self.detonate_paths(files))
            if det is not None:
                det.setEnabled(sandbox.bwrap_available())
        if dirs:
            m.addAction(a["file.open_new_tab"])
            if single:
                m.addAction(icon("utilities-terminal"), "Open in Terminal", lambda: self.open_terminal(dirs[0]))
        elif cwd:
            m.addAction(icon("utilities-terminal"), "Open in Terminal", lambda: self.open_terminal(cwd))
        m.addSeparator()
        m.addAction(icon("edit-cut"), "Cut", lambda: self.copy_selected(cut=True))
        m.addAction(icon("edit-copy"), "Copy", lambda: self.copy_selected(cut=False))
        paste_ctx = m.addAction(icon("edit-paste"), "Paste",
                                lambda: self.paste(dirs[0] if (single and dirs) else cwd))
        if paste_ctx is not None:
            paste_ctx.setEnabled(can_paste)
        if single and dirs:
            pi = m.addAction(icon("edit-paste"), "Paste Into Folder", lambda: self.paste(dirs[0]))
            if pi is not None:
                pi.setEnabled(bool(clip_files))
        m.addAction(icon("edit-copy-path"), "Copy Path", self.copy_path)
        other = self.page.other()
        if other is not None and other.cwd:
            m.addAction(icon("edit-copy"), f"Copy to “{other.title}”", lambda: self.transfer_to_other(False))
            m.addAction(icon("go-next"), f"Move to “{other.title}”", lambda: self.transfer_to_other(True))
        else:
            m.addAction(icon("edit-copy"), "Copy To…", lambda: self.transfer_to_other(False))
            m.addAction(icon("go-next"), "Move To…", lambda: self.transfer_to_other(True))
        m.addSeparator()
        m.addAction(icon("edit-rename"), "Rename", self.rename_selected)
        m.addAction(a["file.duplicate"])
        m.addAction(a["file.symlink"])
        m.addSeparator()
        m.addAction(a["file.compress"])
        if any(archives.is_archive(p) for p in files):
            m.addAction(a["file.extract_here"])
            m.addAction(a["file.extract_to"])
        if single and dirs and dirs[0] not in self.cfg.bookmarks:
            m.addAction(icon("bookmark-new"), "Add to Places", lambda: self.add_bookmark(dirs[0]))
        m.addSeparator()
        m.addAction(icon("user-trash"), "Move to Trash", self.trash_selected)
        m.addAction(icon("edit-delete"), "Delete", self.delete_selected)
        m.addSeparator()
        m.addAction(a["file.properties"])
        m.exec(pos)

    def _extract_archive_members(self, uris: list[str]) -> None:
        parsed = [archives.parse_archive_uri(u) for u in uris]
        valid = [(arc, inner) for p in parsed if p is not None for arc, inner in [p] if inner]
        if not valid:
            return
        default_dest = os.path.dirname(valid[0][0])
        dest = QFileDialog.getExistingDirectory(self, "Extract Selected To", default_dest)
        if not dest:
            return

        def work(job):
            outs = []
            job.total_items = len(valid)
            for arc, inner in valid:
                job.check()
                job.current = inner
                outs.append(archives.extract_member(arc, inner, dest))
                job.done_items += 1
            job.undo = fileops.UndoRecord("Extract from Archive", "create", created=outs)

        self.jobs.start(fileops.CallableJob("Extracting archive items", work, "copy"))

    def properties(self) -> None:
        paths = self.selection() or ([self.pane.cwd] if self.pane.cwd else [])
        if paths:
            PropertiesDialog(paths, self).exec()

    # ================================================================== search
    def _search_view(self, pane: FilePane) -> SearchView:
        sv = self.searches.get(id(pane))
        if sv is None:
            sv = SearchView(self.cfg, lambda: self.backend)
            sv.open_path.connect(lambda p, line: self.open_paths([p], line) if not os.path.isdir(p)
                                 else pane.navigate(p))
            sv.reveal_path.connect(lambda p: pane.navigate(os.path.dirname(p), select=p))
            sv.closed.connect(pane.back)
            sv.message.connect(self.show_message)
            pane.search_host.layout().addWidget(sv)
            self.searches[id(pane)] = sv
        return sv

    def start_search(self, content: bool) -> None:
        pane = self.pane
        root = pane.cwd or os.path.expanduser("~")
        sv = self._search_view(pane)
        pane.navigate(SEARCH + root)
        sv.start(root, content)

    def show_clipboard(self) -> None:
        pane = self.pane
        sv = self._search_view(pane)
        pane.navigate(SEARCH + "clipboard")
        sv.start_clipboard()

    def _launcher_places(self) -> list[tuple[str, str]]:
        places = [(label, path) for label, path, _ic in user_dirs()]
        places += [(os.path.basename(b) or b, b) for b in self.cfg.bookmarks]
        places += [(d.display_name, d.mountpoint) for d in self.monitor.devices if d.mountpoint]
        return places

    def show_palette(self) -> None:
        self.launcher.open_launcher()

    # ================================================================== content search backend
    def _connect_backend(self) -> None:
        from aether import backend as backend_mod

        def done(b, err):
            if err is not None:
                self.backend_error = str(err)
                self.index_label.setText("Content search unavailable")
                self.index_label.setToolTip(str(err))
                log.warning("content search backend unavailable: %s", err)
                return
            self.backend = b
            if b.mode == "local" and self.cfg.autostart_daemon:
                self.run_bg(b.start)
        self.run_bg(lambda: backend_mod.connect(self.cfg), done)

    def _poll_index_status(self) -> None:
        b = self.backend
        if b is None:
            return

        def done(st, err):
            if err is not None or st is None:
                self.index_label.setText("")
                return
            where = "background service" if b.mode == "remote" else "this window"
            if st.indexing and st.progress_total:
                self.index_label.setText(f"Indexing {st.progress_done:,}/{st.progress_total:,}")
            elif st.parked:
                self.index_label.setText(f"{st.parked} files waiting for Ollama")
            elif st.queue:
                self.index_label.setText(f"Indexing ({st.queue} queued)")
            else:
                self.index_label.setText("")
            self.index_label.setToolTip(f"Content search runs in the {where}.\n"
                                        f"{st.files_indexed:,} files indexed · watcher: {st.watcher}\n"
                                        + (f"Last error: {st.last_error}" if st.last_error else ""))
        self.run_bg(b.status, done)

    def reindex(self) -> None:
        if self.backend is None:
            self.show_message(self.backend_error or "Content search is turned off (Settings → Content Search)")
            return
        self.run_bg(lambda: self.backend.reindex(False),
                    lambda _r, e: self.show_message(f"Re-index failed: {e}" if e else "Re-indexing started"))

    # ================================================================== settings & updates
    def show_settings(self, page: str = "General") -> None:
        dlg = SettingsDialog(self.cfg, self.keymap, lambda: self.backend, page, self)
        dlg.applied.connect(lambda: self._settings_applied(dlg))
        dlg.exec()

    def _settings_applied(self, dlg) -> None:
        c = self.cfg
        self.keymap = Keymap(c.keybindings)
        self.apply_keymap()
        app = QApplication.instance()
        app.setPalette(theme_mod.palette(c.theme))
        qss = theme_mod.write_theme_qss(c.theme, c.glass_opacity, overwrite=True)
        app.setStyleSheet(qss)
        dark = theme_mod.is_dark(c.theme)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, dark)
        setup_icon_theme(c.icon_theme, dark)
        self.sidebar.theme = c.theme
        self.launcher.set_theme(c.theme)
        self.thumbs.max_bytes = int(c.thumbnail_max_mb * 1024 * 1024)
        for p in self._all_panes():
            p.single_click = c.single_click
            p.model.show_thumbnails = c.show_thumbnails
            p.set_theme(c.theme)
            p.set_show_hidden(c.show_hidden)
        self.menuBar().setVisible(c.show_menubar)
        self.menu_btn_action.setVisible(not c.show_menubar)
        self.actions_by_id["view.menubar"].setChecked(c.show_menubar)
        self.monitor.show_internal = c.show_internal_partitions
        self.monitor.refresh()
        self.sidebar.clipboard_enabled = c.content_search_enabled and c.enable_clipboard_watcher
        self.sidebar.rebuild()
        b = self.backend
        if b is not None:
            self.run_bg(lambda: (b.set_watcher(c.enable_file_watcher), b.set_clipboard(c.enable_clipboard_watcher)))
        elif c.content_search_enabled:
            self._connect_backend()

    def _on_qss_reloaded(self, qss: str) -> None:
        app = QApplication.instance()
        if app is not None and qss != app.styleSheet():
            app.setStyleSheet(qss)
            self.show_message("Reloaded theme.qss", 2.5)

    # ================================================================== Rice Studio
    def _apply_theme_live(self) -> None:
        """Push cfg.theme / cfg.glass_opacity to the whole UI without restarting."""
        c = self.cfg
        app = QApplication.instance()
        app.setPalette(theme_mod.palette(c.theme))
        qss = theme_mod.write_theme_qss(c.theme, c.glass_opacity, overwrite=True)
        app.setStyleSheet(qss)
        dark = theme_mod.is_dark(c.theme)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, dark)
        setup_icon_theme(c.icon_theme, dark)
        self.sidebar.theme = c.theme
        self.launcher.set_theme(c.theme)
        for p in self._all_panes():
            p.set_theme(c.theme)

    def _preview_rice(self, r: dict) -> None:
        from aether import rice as rice_mod
        self.cfg.values["theme"] = rice_mod.theme_dict(r)
        self.cfg.values["glass_opacity"] = r["glass"]
        self._apply_theme_live()
        if self.motion is not None:
            self.motion.reconfigure(r)

    def open_rice_studio(self) -> None:
        from aether.ui.ricing import RiceStudio
        old_theme = self.cfg.values["theme"]
        old_glass = self.cfg.values["glass_opacity"]
        dlg = RiceStudio(self.cfg.get("rice") or {}, self)
        dlg.preview.connect(self._preview_rice)
        if dlg.exec():
            r = dlg.result_rice()
            self._preview_rice(r)
            self.cfg.values["rice"] = r
            try:
                self.cfg.save()
            except OSError as exc:
                self.error("Rice Studio", f"Could not save your rice:\n{exc}")
                return
            self.show_message("Rice saved ✨", 3)
        elif not self.cfg.get("rice"):
            # never riced before: Cancel goes back to the exact theme you had, not a rice version of it
            self.cfg.values["theme"] = old_theme
            self.cfg.values["glass_opacity"] = old_glass
            self._apply_theme_live()

    def _on_config_reloaded(self) -> None:
        from aether import config
        fresh = config.load(self.cfg.path, create=False)
        if fresh.values.get("theme") != self.cfg.values.get("theme") or \
                fresh.values.get("glass_opacity") != self.cfg.values.get("glass_opacity"):
            self.cfg.values["theme"] = fresh.values["theme"]
            self.cfg.values["glass_opacity"] = fresh.values["glass_opacity"]
            app = QApplication.instance()
            if app is not None:
                app.setPalette(theme_mod.palette(self.cfg.theme))
                qss = theme_mod.write_theme_qss(self.cfg.theme, self.cfg.glass_opacity, overwrite=True)
                app.setStyleSheet(qss)
            self.sidebar.theme = self.cfg.theme
            self.launcher.set_theme(self.cfg.theme)
            for p in self._all_panes():
                p.set_theme(self.cfg.theme)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if hasattr(self, "launcher") and self.launcher.isVisible():
            self.launcher.reposition()

    def _maybe_check_updates(self) -> None:
        if not self.cfg.check_updates or not updater.repo_configured():
            return
        stamp = os.path.join(state_dir(), "last-update-check")
        try:
            if time.time() - os.path.getmtime(stamp) < 6 * 3600:
                return
        except OSError:
            pass

        def done(rel, err):
            try:
                with open(stamp, "w", encoding="utf-8") as fh:
                    fh.write(str(time.time()))
            except OSError:
                pass
            if err is not None or rel is None or not updater.is_newer(rel.version):
                return
            self.release = rel
            self.show_banner(f"{APP_NAME} {rel.version} is available (you have {__version__}).", "Update…",
                             lambda: UpdateDialog(rel, self).exec())
        self.run_bg(updater.check_latest, done)

    # ================================================================== session
    def save_session(self) -> None:
        tabs = []
        for i in range(self.tabs.count()):
            page = self.tabs.widget(i)
            locs = [p.cwd for p in page.panes if p.cwd]
            if locs:
                tabs.append(locs)
        data = {
            "tabs": tabs, "current": self.tabs.currentIndex(),
            "geometry": base64.b64encode(bytes(self.saveGeometry())).decode(),
            "splitter": base64.b64encode(bytes(self.split.saveState())).decode(),
            "sidebar": self.sidebar.isVisible(),
        }
        try:
            path = os.path.join(state_dir(), "session.json")
            with open(path + ".tmp", "w", encoding="utf-8") as fh:
                json.dump(data, fh)
            os.replace(path + ".tmp", path)
        except OSError as exc:
            log.warning("could not save session: %s", exc)

    def _restore_session(self) -> bool:
        try:
            with open(os.path.join(state_dir(), "session.json"), encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return False
        try:
            if data.get("geometry"):
                self.restoreGeometry(QByteArray(base64.b64decode(data["geometry"])))
            if data.get("splitter"):
                self.split.restoreState(QByteArray(base64.b64decode(data["splitter"])))
            self.info.setVisible(self.cfg.show_info_panel)
            self.sidebar.setVisible(data.get("sidebar", True))
            self.actions_by_id["view.sidebar"].setChecked(self.sidebar.isVisible())
        except (ValueError, TypeError):
            pass
        for locs in data.get("tabs", []):
            locs = [loc for loc in locs if os.path.isdir(loc)]
            if locs:
                self.new_tab(locs[0], locs[1] if len(locs) > 1 else None)
        if self.tabs.count():
            self.tabs.setCurrentIndex(min(max(0, int(data.get("current", 0))), self.tabs.count() - 1))
            return True
        return False

    def closeEvent(self, event) -> None:  # noqa: N802
        if self.jobs.jobs:
            ans = QMessageBox.question(self, "Operations Running",
                                       "File operations are still running. Cancel them and quit?")
            if ans != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            self.jobs.cancel_all()
        self.save_session()
        self.monitor.stop()
        self.theme_watcher.stop()
        self.terminal.shutdown()
        self.info.video_peek.stop()
        if self.backend is not None:
            try:
                self.backend.close()
            except Exception:  # noqa: BLE001
                log.exception("closing backend")
        super().closeEvent(event)
