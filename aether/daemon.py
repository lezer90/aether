"""Background indexing service: initial scan, filesystem watcher and clipboard listener.

Threads
-------
* ``aether-indexer``  - single worker that owns all writes; consumes a debounced queue
* ``watchdog``        - inotify observer feeding the queue (``watchdog`` package)
* ``aether-clipboard``- ``wl-paste --watch`` subprocess reader, or ``cliphist`` poller

Everything is restartable from the UI. When Ollama is offline the affected paths are
parked and retried automatically once it comes back.
"""

from __future__ import annotations

import base64
import enum
import logging
import os
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from aether import parser
from aether.database import AetherDB
from aether.embedder import EmbeddingError

log = logging.getLogger(__name__)

DEBOUNCE_S = 1.2
RETRY_INTERVAL_S = 30.0


class Op(enum.Enum):
    UPSERT = "upsert"
    DELETE = "delete"
    RESCAN = "rescan"     # walk a directory (e.g. one that was moved in)
    PRUNE = "prune"       # drop index entries for files that vanished
    FULL = "full"         # full re-index (force=True re-embeds everything)


@dataclass
class DaemonStatus:
    running: bool = False
    watcher: str = "stopped"            # stopped | watching | unavailable | error
    clipboard: str = "stopped"          # stopped | wl-paste | cliphist | unavailable | disabled
    indexing: bool = False
    progress_done: int = 0
    progress_total: int = 0
    queue: int = 0
    parked: int = 0                     # waiting for Ollama
    last_error: str = ""
    last_indexed: str = ""
    files_indexed: int = 0
    clipboard_entries: int = 0
    watched_dirs: list[str] = field(default_factory=list)


class _Handler:
    """watchdog event handler (built lazily so importing this module never needs watchdog)."""

    def __new__(cls, daemon: "AetherDaemon"):
        from watchdog.events import FileSystemEventHandler

        class Handler(FileSystemEventHandler):
            def on_any_event(self, event):  # noqa: D401 - watchdog API
                try:
                    daemon._on_fs_event(event)
                except Exception:  # noqa: BLE001 - never kill the observer thread
                    log.exception("fs event handling failed")

        return Handler()


class AetherDaemon:
    def __init__(self, cfg, db: AetherDB, on_change: Callable[[], None] | None = None):
        self.cfg = cfg
        self.db = db
        self.on_change = on_change or (lambda: None)
        self.status = DaemonStatus()
        self.ignore_dirs = frozenset(cfg.ignore_dirs)
        self._pending: dict[str, tuple[Op, float, bool]] = {}   # path -> (op, due, force)
        self._parked: set[str] = set()
        self._cv = threading.Condition()
        self._stop = threading.Event()
        self._cancel_scan = threading.Event()
        self._worker: threading.Thread | None = None
        self._observer = None
        self._clip_thread: threading.Thread | None = None
        self._clip_proc: subprocess.Popen | None = None
        self._clip_stop = threading.Event()
        self._last_clip = ""
        self.watcher_enabled = bool(cfg.enable_file_watcher)
        self.clipboard_enabled = bool(cfg.enable_clipboard_watcher)

    # ================================================================== lifecycle
    @property
    def running(self) -> bool:
        return self.status.running

    def start(self, initial_scan: bool = True) -> None:
        if self.status.running:
            return
        self._stop.clear()
        self._cancel_scan.clear()
        self.status.running = True
        self.status.last_error = ""
        self._worker = threading.Thread(target=self._work_loop, name="aether-indexer", daemon=True)
        self._worker.start()
        if self.watcher_enabled:
            self._start_watcher()
        else:
            self.status.watcher = "stopped"
        if self.clipboard_enabled:
            self._start_clipboard()
        else:
            self.status.clipboard = "disabled"
        if initial_scan:
            self.enqueue_full(force=False)
        self._changed()

    def stop(self, timeout: float = 5.0) -> None:
        if not self.status.running:
            return
        self._stop.set()
        self._cancel_scan.set()
        self._stop_watcher()
        self._stop_clipboard()
        with self._cv:
            self._cv.notify_all()
        if self._worker:
            self._worker.join(timeout)
        self._worker = None
        self.status.running = False
        self.status.indexing = False
        self.status.watcher = "stopped"
        self.status.clipboard = "stopped" if self.clipboard_enabled else "disabled"
        self._changed()

    def toggle(self) -> bool:
        if self.status.running:
            self.stop()
        else:
            self.start()
        return self.status.running

    def set_watcher(self, enabled: bool) -> None:
        self.watcher_enabled = enabled
        if not self.status.running:
            self._changed()
            return
        if enabled:
            self._start_watcher()
        else:
            self._stop_watcher()
        self._changed()

    def set_clipboard(self, enabled: bool) -> None:
        self.clipboard_enabled = enabled
        if not self.status.running:
            self.status.clipboard = "stopped" if enabled else "disabled"
            self._changed()
            return
        if enabled:
            self._start_clipboard()
        else:
            self._stop_clipboard()
            self.status.clipboard = "disabled"
        self._changed()

    def _changed(self) -> None:
        with self._cv:
            self.status.queue = len(self._pending)
            self.status.parked = len(self._parked)
        try:
            self.on_change()
        except Exception:  # noqa: BLE001 - UI callbacks must not break the daemon
            log.exception("on_change callback failed")

    # ================================================================== queue
    def enqueue(self, path: str, op: Op = Op.UPSERT, delay: float = DEBOUNCE_S, force: bool = False) -> None:
        with self._cv:
            prev = self._pending.get(path)
            if prev and prev[0] is Op.FULL:
                force = force or prev[2]  # a queued forced re-index stays forced
            self._pending[path] = (op, time.monotonic() + delay, force)
            self.status.queue = len(self._pending)
            self._cv.notify_all()

    def enqueue_full(self, force: bool = False) -> None:
        """Re-index everything in watch_dirs + notes_dir (force re-embeds unchanged files)."""
        self._cancel_scan.set()  # abort a running scan; the new one supersedes it
        self.enqueue("<full>", Op.FULL, delay=0.0, force=force)

    # ================================================================== worker
    def _next_item(self) -> tuple[str, Op, bool] | None:
        with self._cv:
            while not self._stop.is_set():
                now = time.monotonic()
                due = [(p, v) for p, v in self._pending.items() if v[1] <= now]
                if due:
                    # full scans first, then deletes, then upserts
                    rank = {Op.FULL: 0, Op.PRUNE: 1, Op.DELETE: 2, Op.RESCAN: 3, Op.UPSERT: 4}
                    path, (op, _due, force) = min(due, key=lambda x: (rank[x[1][0]], x[1][1]))
                    del self._pending[path]
                    self.status.queue = len(self._pending)
                    return path, op, force
                wait = min((v[1] for v in self._pending.values()), default=now + RETRY_INTERVAL_S) - now
                self._cv.wait(timeout=max(0.05, min(wait, RETRY_INTERVAL_S)))
                if self._parked and not self._pending:
                    return "<retry>", Op.UPSERT, False
        return None

    def _work_loop(self) -> None:
        last_retry = 0.0
        while not self._stop.is_set():
            item = self._next_item()
            if item is None:
                break
            path, op, force = item
            try:
                if path == "<retry>":
                    if time.monotonic() - last_retry >= RETRY_INTERVAL_S:
                        last_retry = time.monotonic()
                        self._retry_parked()
                    continue
                if op is Op.FULL:
                    self._full_scan(force)
                elif op is Op.PRUNE:
                    removed = self.db.prune_missing(self.cfg.all_index_dirs)
                    if removed:
                        log.info("pruned %d stale files", removed)
                elif op is Op.RESCAN:
                    self._scan_dirs([path], force=False)
                elif op is Op.DELETE:
                    self.db.delete_file(path)
                else:
                    self._index_one(path, force)
            except Exception as exc:  # noqa: BLE001 - keep the worker alive no matter what
                log.exception("indexer error on %s", path)
                self.status.last_error = f"{os.path.basename(path)}: {exc}"
            finally:
                self._changed()
        self.status.indexing = False

    def _index_one(self, path: str, force: bool = False) -> bool:
        """Index one file. Returns False if embedding failed (path parked for retry)."""
        try:
            outcome = self.db.upsert_file(path, force=force)
        except EmbeddingError as exc:
            with self._cv:
                self._parked.add(path)
            self.status.last_error = str(exc)
            return False
        if outcome.status == "indexed":
            self.status.files_indexed += 1
            self.status.last_indexed = path
            with self._cv:
                self._parked.discard(path)
        elif outcome.status == "failed":
            self.status.last_error = outcome.error
        return True

    def _retry_parked(self) -> None:
        if not self._parked:
            return
        state, _ = self.db.embedder.check()
        if state != "online":
            return
        with self._cv:
            paths, self._parked = list(self._parked), set()
        log.info("Ollama is back; retrying %d parked items", len(paths))
        self.status.last_error = ""
        for p in paths:
            if p.startswith("clip:"):
                continue
            self.enqueue(p, Op.UPSERT, delay=0.0)

    def _scan_dirs(self, roots: list[str], force: bool) -> None:
        files: list[str] = []
        for root in roots:
            if os.path.isfile(root):
                files.append(root)
                continue
            for f in parser.iter_files(root, self.ignore_dirs, self.cfg.index_hidden_dirs):
                if self._cancel_scan.is_set() or self._stop.is_set():
                    return
                files.append(f)
        self.status.indexing = True
        self.status.progress_total += len(files)
        self._changed()
        last_ping = 0.0
        try:
            for path in files:
                if self._cancel_scan.is_set() or self._stop.is_set():
                    return
                ok = self._index_one(path, force)
                self.status.progress_done += 1
                if not ok:
                    # Ollama is down: park the rest instead of hammering it file by file
                    rest = files[files.index(path) + 1:]
                    with self._cv:
                        self._parked.update(rest)
                    self.status.progress_done += len(rest)
                    return
                if time.monotonic() - last_ping > 0.25:
                    last_ping = time.monotonic()
                    self._changed()
        finally:
            if self.status.progress_done >= self.status.progress_total:
                self.status.indexing = False
                self.status.progress_done = self.status.progress_total = 0

    def _full_scan(self, force: bool) -> None:
        self._cancel_scan.clear()
        self.status.progress_done = self.status.progress_total = 0
        dirs = self.cfg.existing_index_dirs()
        self.status.watched_dirs = dirs
        if not dirs:
            self.status.last_error = "none of watch_dirs / notes_dir exist - edit config.json"
            return
        self._scan_dirs(dirs, force)
        if not self._cancel_scan.is_set() and not self._stop.is_set():
            removed = self.db.prune_missing(self.cfg.all_index_dirs)
            if removed:
                log.info("pruned %d stale files", removed)
            if self.cfg.enable_clipboard_watcher:
                self.db.trim_clipboard(self.cfg.clipboard_max_entries)

    # ================================================================== file watcher
    def _start_watcher(self) -> None:
        if self._observer is not None:
            return
        try:
            from watchdog.observers import Observer
        except ImportError:
            self.status.watcher = "unavailable"
            self.status.last_error = "watchdog is not installed: pip install watchdog"
            return
        dirs = self.cfg.existing_index_dirs()
        self.status.watched_dirs = dirs
        if not dirs:
            self.status.watcher = "error"
            self.status.last_error = "no existing watch_dirs to watch"
            return
        observer = Observer()
        handler = _Handler(self)
        try:
            for d in dirs:
                observer.schedule(handler, d, recursive=True)
            observer.daemon = True
            observer.start()
        except OSError as exc:  # e.g. inotify watch limit reached
            self.status.watcher = "error"
            self.status.last_error = (f"file watcher failed: {exc}. Try: "
                                      "sudo sysctl fs.inotify.max_user_watches=524288")
            return
        self._observer = observer
        self.status.watcher = "watching"

    def _stop_watcher(self) -> None:
        obs, self._observer = self._observer, None
        if obs is not None:
            try:
                obs.stop()
                obs.join(timeout=3)
            except Exception:  # noqa: BLE001
                log.exception("stopping observer failed")
        self.status.watcher = "stopped"

    def _relevant(self, path: str) -> bool:
        return not parser.is_ignored_path(path, self.ignore_dirs, self.cfg.index_hidden_dirs)

    def _on_fs_event(self, event) -> None:
        etype = event.event_type  # created | modified | deleted | moved | closed | opened
        if etype in ("opened", "closed_no_write"):
            return
        src = os.fsdecode(event.src_path)
        dest = os.fsdecode(getattr(event, "dest_path", "") or "")
        if event.is_directory:
            if etype == "moved":
                self.enqueue("<prune>", Op.PRUNE, delay=3.0)
                if dest and self._relevant(os.path.join(dest, "x")):
                    self.enqueue(dest, Op.RESCAN, delay=2.0)
            elif etype == "deleted":
                self.enqueue("<prune>", Op.PRUNE, delay=3.0)
            return
        if etype == "moved":
            if parser.classify(src) and self._relevant(src):
                self.enqueue(src, Op.DELETE, delay=0.3)
            if dest and parser.classify(dest) and self._relevant(dest):
                self.enqueue(dest, Op.UPSERT)
            return
        if not parser.classify(src) or not self._relevant(src):
            return
        if etype == "deleted":
            self.enqueue(src, Op.DELETE, delay=0.3)
        elif etype in ("created", "modified", "closed"):
            self.enqueue(src, Op.UPSERT)

    # ================================================================== clipboard
    def clipboard_backend(self) -> str | None:
        if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wl-paste"):
            return "wl-paste"
        if shutil.which("cliphist") and shutil.which("wl-paste"):
            return "cliphist"
        return None

    def _start_clipboard(self) -> None:
        if self._clip_thread and self._clip_thread.is_alive():
            return
        backend = self.clipboard_backend()
        if backend is None:
            self.status.clipboard = "unavailable"
            return
        self._clip_stop.clear()
        target = self._clip_wlpaste if backend == "wl-paste" else self._clip_cliphist
        self._clip_thread = threading.Thread(target=target, name="aether-clipboard", daemon=True)
        self._clip_thread.start()
        self.status.clipboard = backend

    def _stop_clipboard(self) -> None:
        self._clip_stop.set()
        proc, self._clip_proc = self._clip_proc, None
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
        if self._clip_thread:
            self._clip_thread.join(timeout=3)
        self._clip_thread = None

    def _clip_wlpaste(self) -> None:
        # wl-paste runs the command once per clipboard change with the content on stdin;
        # base64 keeps multi-line / binary-ish content on exactly one output line.
        argv = ["wl-paste", "--type", "text", "--watch", "sh", "-c", "base64 -w0; echo"]
        backoff = 1.0
        while not self._clip_stop.is_set():
            try:
                self._clip_proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                                   stdin=subprocess.DEVNULL)
            except OSError as exc:
                self.status.clipboard = "unavailable"
                self.status.last_error = f"wl-paste: {exc}"
                self._changed()
                return
            assert self._clip_proc.stdout is not None
            for raw in self._clip_proc.stdout:
                if self._clip_stop.is_set():
                    break
                try:
                    text = base64.b64decode(raw.strip()).decode("utf-8")
                except (ValueError, UnicodeDecodeError):
                    continue  # binary content (images etc.)
                self._handle_clip(text)
                backoff = 1.0
            if self._clip_stop.is_set():
                break
            # wl-paste exited (compositor restart?) - restart with backoff
            self._clip_stop.wait(backoff)
            backoff = min(backoff * 2, 30.0)

    def _clip_cliphist(self) -> None:
        last_id = None
        while not self._clip_stop.wait(1.5):
            try:
                out = subprocess.run(["cliphist", "list"], capture_output=True, timeout=5,
                                     stdin=subprocess.DEVNULL).stdout
                first = out.split(b"\n", 1)[0]
                if not first:
                    continue
                entry_id = first.split(b"\t", 1)[0]
                if entry_id == last_id:
                    continue
                first_run = last_id is None
                last_id = entry_id
                if first_run:
                    continue  # don't re-index the existing history head on startup
                data = subprocess.run(["cliphist", "decode"], input=first, capture_output=True,
                                      timeout=5).stdout
                self._handle_clip(data.decode("utf-8"))
            except (OSError, subprocess.SubprocessError, UnicodeDecodeError):
                continue

    def _handle_clip(self, text: str) -> None:
        if self._clip_stop.is_set():
            return
        stripped = text.strip()
        if len(stripped) < self.cfg.clipboard_min_chars or stripped == self._last_clip:
            return
        self._last_clip = stripped
        try:
            self.db.upsert_clipboard_entry(stripped, time.time(), self.cfg.clipboard_max_chars)
            self.status.clipboard_entries += 1
        except EmbeddingError as exc:
            self.status.last_error = f"clipboard not indexed: {exc}"
        except Exception as exc:  # noqa: BLE001
            log.exception("clipboard indexing failed")
            self.status.last_error = f"clipboard: {exc}"
        self._changed()
