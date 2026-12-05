"""One interface to the content-search index, wherever it runs.

* :class:`LocalBackend`  - the index lives inside the Aether window process (indexing stops
  when the window closes).
* :class:`RemoteBackend` - the background service owns the index; the window is a client.

:func:`connect` picks the right one automatically.
"""

from __future__ import annotations

import logging
import time

from aether.daemon import DaemonStatus
from aether.database import SearchResult
from aether.service import IndexLock, ServiceClient

log = logging.getLogger(__name__)


class BackendUnavailable(Exception):
    pass


class LocalBackend:
    mode = "local"

    def __init__(self, cfg):
        from aether.daemon import AetherDaemon
        from aether.database import AetherDB
        from aether.embedder import OllamaEmbedder

        self.lock = IndexLock()
        if not self.lock.acquire():
            raise BackendUnavailable("another Aether process owns the index")
        try:
            self.cfg = cfg
            self.embedder = OllamaEmbedder(cfg.ollama_host, cfg.embed_model, cfg.request_timeout_s)
            self.db = AetherDB.from_config(cfg, self.embedder)
            self.daemon = AetherDaemon(cfg, self.db)
        except Exception:
            self.lock.release()
            raise

    # search -------------------------------------------------------------
    def search(self, query: str, category=None, limit: int = 25) -> list[SearchResult]:
        return self.db.search(query, category, limit)

    def clipboard_history(self, limit: int = 200) -> list[SearchResult]:
        return self.db.clipboard_history(limit)

    def delete_entry(self, entry_id: str) -> None:
        self.db.delete_entry(entry_id)

    def count(self) -> int:
        return self.db.count()

    # status & control ---------------------------------------------------
    def status(self) -> DaemonStatus:
        return self.daemon.status

    def ollama_check(self) -> tuple[str, str]:
        return self.embedder.check()

    @property
    def ollama_status(self) -> tuple[str, str]:
        return self.embedder.status

    @property
    def running(self) -> bool:
        return self.daemon.running

    def start(self) -> None:
        self.daemon.start()

    def stop(self) -> None:
        self.daemon.stop()

    def reindex(self, force: bool = False) -> None:
        if not self.daemon.running:
            self.daemon.start(initial_scan=False)
        self.daemon.enqueue_full(force=force)

    def set_watcher(self, enabled: bool) -> None:
        self.daemon.set_watcher(enabled)

    def set_clipboard(self, enabled: bool) -> None:
        self.daemon.set_clipboard(enabled)

    def skip_clipboard(self, text: str) -> None:
        self.daemon._last_clip = text.strip()

    def close(self) -> None:
        self.daemon.stop(timeout=3)
        self.db.close()
        self.lock.release()


class RemoteBackend:
    mode = "service"

    def __init__(self, client: ServiceClient | None = None):
        self.client = client or ServiceClient()
        if not self.client.alive():
            raise BackendUnavailable("background service is not running")
        self._status = DaemonStatus()
        self._ollama: tuple[str, str] = ("unknown", "not checked yet")

    @staticmethod
    def _results(rows) -> list[SearchResult]:
        return [SearchResult(**r) for r in rows or []]

    def search(self, query: str, category=None, limit: int = 25) -> list[SearchResult]:
        return self._results(self.client.call("search", query=query, category=category, limit=limit, timeout=120))

    def clipboard_history(self, limit: int = 200) -> list[SearchResult]:
        return self._results(self.client.call("clipboard_history", limit=limit))

    def delete_entry(self, entry_id: str) -> None:
        self.client.call("delete_entry", id=entry_id)

    def count(self) -> int:
        return int(self.client.call("count") or 0)

    def status(self) -> DaemonStatus:
        try:
            data = self.client.call("status", timeout=2)
            self._status = DaemonStatus(**data)
        except (OSError, RuntimeError, ValueError, TypeError):
            self._status.running = False
            self._status.last_error = "background service not responding"
        return self._status

    def ollama_check(self) -> tuple[str, str]:
        try:
            state, detail = self.client.call("ollama", timeout=5)
            self._ollama = (state, detail)
        except (OSError, RuntimeError, ValueError):
            self._ollama = ("error", "background service not responding")
        return self._ollama

    @property
    def ollama_status(self) -> tuple[str, str]:
        return self._ollama

    @property
    def running(self) -> bool:
        return self._status.running

    def start(self) -> None:
        self.client.call("start")

    def stop(self) -> None:
        self.client.call("stop", timeout=15)

    def reindex(self, force: bool = False) -> None:
        self.client.call("reindex", force=force)

    def set_watcher(self, enabled: bool) -> None:
        self.client.call("set_watcher", enabled=enabled)

    def set_clipboard(self, enabled: bool) -> None:
        self.client.call("set_clipboard", enabled=enabled)

    def skip_clipboard(self, text: str) -> None:
        try:
            self.client.call("skip_clipboard", text=text, timeout=2)
        except (OSError, RuntimeError):
            pass

    def close(self) -> None:
        pass  # the service keeps running on its own


def connect(cfg, wait: float = 4.0):
    """Use the background service if it runs, otherwise own the index in-process."""
    client = ServiceClient()
    if client.alive():
        return RemoteBackend(client)
    try:
        return LocalBackend(cfg)
    except BackendUnavailable:
        # the service holds the lock but is still starting up: wait for its socket
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            if client.alive():
                return RemoteBackend(client)
            time.sleep(0.25)
        raise
