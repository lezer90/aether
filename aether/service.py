"""Background indexing service (runs without the window).

``aether --service`` starts a headless indexer that owns the search index and keeps it
up to date while you work, even when the Aether window is closed. It is normally run
by systemd as a *user* service (see :func:`install_service`), so it starts at login,
restarts on failure and stops at logout.

The window talks to it over a private Unix socket (``$XDG_RUNTIME_DIR/aether/indexer.sock``,
mode 0600) using newline-delimited JSON-RPC. Exactly one process owns the index at a
time; this is enforced with an exclusive lock file.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import shutil
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time
from dataclasses import asdict

from aether import HOMEPAGE
from aether import config as config_mod

log = logging.getLogger(__name__)

SERVICE_NAME = "aether-indexer.service"


def socket_path() -> str:
    return os.path.join(config_mod.runtime_dir(), "indexer.sock")


def lock_path() -> str:
    return os.path.join(config_mod.runtime_dir(), "indexer.lock")


class IndexLock:
    """Exclusive, process-wide ownership of the search index (released automatically on exit)."""

    def __init__(self):
        self.fd: int | None = None

    def acquire(self) -> bool:
        fd = os.open(lock_path(), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode())
        self.fd = fd
        return True

    def release(self) -> None:
        if self.fd is not None:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_UN)
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None


def _ensure_wayland_env() -> None:
    """systemd user services often lack WAYLAND_DISPLAY; find the compositor socket ourselves."""
    if os.environ.get("WAYLAND_DISPLAY"):
        return
    runtime = os.environ.get("XDG_RUNTIME_DIR", "")
    try:
        sockets = sorted(n for n in os.listdir(runtime) if n.startswith("wayland-") and not n.endswith(".lock"))
    except OSError:
        return
    if sockets:
        os.environ["WAYLAND_DISPLAY"] = sockets[0]
        log.info("using WAYLAND_DISPLAY=%s", sockets[0])


# =========================================================================== RPC


def result_to_dict(r) -> dict:
    return asdict(r)


class _Handler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        service: IndexService = self.server.service  # type: ignore[attr-defined]
        for raw in self.rfile:
            try:
                req = json.loads(raw)
                method, params = req.get("method", ""), req.get("params") or {}
                result = service.dispatch(method, params)
                resp = {"id": req.get("id"), "result": result}
            except Exception as exc:  # noqa: BLE001 - errors go back to the client
                log.debug("rpc error", exc_info=True)
                resp = {"id": None, "error": f"{type(exc).__name__}: {exc}"}
            try:
                self.wfile.write((json.dumps(resp) + "\n").encode())
                self.wfile.flush()
            except OSError:
                return


class _Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True


class IndexService:
    def __init__(self, cfg):
        from aether.daemon import AetherDaemon
        from aether.database import AetherDB
        from aether.embedder import OllamaEmbedder

        self.cfg = cfg
        self.embedder = OllamaEmbedder(cfg.ollama_host, cfg.embed_model, cfg.request_timeout_s)
        self.db = AetherDB.from_config(cfg, self.embedder)
        self.daemon = AetherDaemon(cfg, self.db)
        self.server: _Server | None = None
        self.started = time.time()
        self._stop = threading.Event()

    def dispatch(self, method: str, p: dict):
        d, db = self.daemon, self.db
        if method == "ping":
            return {"pid": os.getpid(), "uptime": time.time() - self.started}
        if method == "status":
            return asdict(d.status)
        if method == "count":
            return db.count()
        if method == "ollama":
            return list(self.embedder.check())
        if method == "search":
            return [result_to_dict(r) for r in db.search(p["query"], p.get("category"), int(p.get("limit", 10)))]
        if method == "clipboard_history":
            return [result_to_dict(r) for r in db.clipboard_history(int(p.get("limit", 200)))]
        if method == "delete_entry":
            db.delete_entry(p["id"])
            return True
        if method == "reindex":
            if not d.running:
                d.start(initial_scan=False)
            d.enqueue_full(force=bool(p.get("force")))
            return True
        if method == "start":
            d.start()
            return True
        if method == "stop":
            d.stop()
            return True
        if method == "set_watcher":
            d.set_watcher(bool(p["enabled"]))
            return True
        if method == "set_clipboard":
            d.set_clipboard(bool(p["enabled"]))
            return True
        if method == "skip_clipboard":
            d._last_clip = p.get("text", "").strip()
            return True
        if method == "shutdown":
            threading.Thread(target=self.stop, daemon=True).start()
            return True
        raise ValueError(f"unknown method {method!r}")

    def serve(self) -> None:
        path = socket_path()
        if os.path.exists(path):
            os.unlink(path)  # stale socket; we hold the lock so nobody else is serving
        old_umask = os.umask(0o177)
        try:
            self.server = _Server(path, _Handler)
        finally:
            os.umask(old_umask)
        self.server.service = self  # type: ignore[attr-defined]
        self.daemon.start()
        log.info("indexer service listening on %s", path)
        try:
            self.server.serve_forever(poll_interval=0.5)
        finally:
            self.daemon.stop()
            try:
                os.unlink(path)
            except OSError:
                pass

    def stop(self) -> None:
        if self.server:
            self.server.shutdown()


def run_service() -> int:
    """Entry point for ``aether --service``."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                        stream=sys.stderr)
    os.environ.setdefault("ANONYMIZED_TELEMETRY", "False")
    cfg = config_mod.load()
    if not cfg.content_search_enabled:
        log.error("content search is disabled in config.json; nothing to do")
        return 0
    lock = IndexLock()
    if not lock.acquire():
        log.error("another Aether process already owns the index (%s)", lock_path())
        return 1
    _ensure_wayland_env()
    service = IndexService(cfg)
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=service.stop, daemon=True).start())
    signal.signal(signal.SIGINT, lambda *_: threading.Thread(target=service.stop, daemon=True).start())
    try:
        service.serve()
    finally:
        lock.release()
    return 0


# =========================================================================== client


class ServiceClient:
    """Tiny blocking JSON-RPC client (one connection per call; calls are rare and cheap)."""

    def __init__(self, path: str | None = None, timeout: float = 30.0):
        self.path = path or socket_path()
        self.timeout = timeout

    def call(self, method: str, timeout: float | None = None, **params):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout or self.timeout)
            s.connect(self.path)
            s.sendall((json.dumps({"id": 1, "method": method, "params": params}) + "\n").encode())
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
        resp = json.loads(buf or b"{}")
        if "error" in resp:
            raise RuntimeError(resp["error"])
        return resp.get("result")

    def alive(self) -> bool:
        try:
            self.call("ping", timeout=1.5)
            return True
        except (OSError, ValueError, RuntimeError):
            return False


# =========================================================================== systemd integration


def _exec_start() -> str:
    """The command systemd should run (prefers the installed launcher)."""
    launcher = os.path.expanduser("~/.local/bin/aether")
    if os.path.exists(launcher):
        return f"{launcher} --service"
    if shutil.which("aether") and sys.argv and "aether" in os.path.basename(sys.argv[0]):
        return f"{shutil.which('aether')} --service"
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return f"{sys.executable} {os.path.join(root, 'main.py')} --service"


def unit_text() -> str:
    return f"""[Unit]
Description=Aether content-search indexer
Documentation={HOMEPAGE}
After=default.target

[Service]
Type=simple
ExecStart={_exec_start()}
Restart=on-failure
RestartSec=10
Nice=10
IOSchedulingClass=idle
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=default.target
"""


def unit_path() -> str:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "systemd", "user", SERVICE_NAME)


def _systemctl(*args: str) -> subprocess.CompletedProcess:
    if not shutil.which("systemctl"):
        raise RuntimeError("systemd is not available on this system")
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=30)


def service_enabled() -> bool:
    try:
        return _systemctl("is-enabled", SERVICE_NAME).stdout.strip() == "enabled"
    except (RuntimeError, OSError, subprocess.SubprocessError):
        return False


def service_active() -> bool:
    try:
        return _systemctl("is-active", SERVICE_NAME).stdout.strip() == "active"
    except (RuntimeError, OSError, subprocess.SubprocessError):
        return False


def install_service() -> None:
    path = unit_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(unit_text())
    _systemctl("daemon-reload")
    proc = _systemctl("enable", "--now", SERVICE_NAME)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or "systemctl enable failed")


def uninstall_service() -> None:
    _systemctl("disable", "--now", SERVICE_NAME)
    try:
        os.unlink(unit_path())
    except FileNotFoundError:
        pass
    _systemctl("daemon-reload")
