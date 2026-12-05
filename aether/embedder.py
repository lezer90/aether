"""Ollama embedding client built on the standard library only.

Uses ``POST {host}/api/embeddings`` with ``{"model": ..., "prompt": ...}``.
``nomic-embed-text`` is trained with task prefixes, so documents are embedded as
``search_document: ...`` and queries as ``search_query: ...`` - this noticeably
improves retrieval quality. Prefixes are only added for nomic models.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
import urllib.request
from collections import OrderedDict

log = logging.getLogger(__name__)

MAX_INPUT_CHARS = 8000  # nomic-embed-text has an 8k token context; stay well inside it


class EmbeddingError(Exception):
    """Embedding failed. ``offline`` is True when Ollama could not be reached at all."""

    def __init__(self, message: str, offline: bool = False):
        super().__init__(message)
        self.offline = offline


class OllamaEmbedder:
    def __init__(self, host: str = "http://localhost:11434", model: str = "nomic-embed-text",
                 timeout: float = 30.0):
        self.host = host.rstrip("/")
        self.model = model
        self.timeout = timeout
        self._query_cache: OrderedDict[str, list[float]] = OrderedDict()
        self._lock = threading.Lock()
        self._status: tuple[str, str] = ("unknown", "not checked yet")
        self._status_time = 0.0
        self._batch_supported: bool | None = None

    # ------------------------------------------------------------------ http
    def _request(self, path: str, payload: dict | None = None, timeout: float | None = None) -> dict:
        url = f"{self.host}{path}"
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(url, data=data, method="POST" if data is not None else "GET",
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                body = resp.read()
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = json.loads(exc.read().decode() or "{}").get("error", "")
            except (ValueError, OSError):
                pass
            if exc.code == 404 and "model" in detail.lower() and "not found" in detail.lower():
                raise EmbeddingError(
                    f"model '{self.model}' is not installed - run: ollama pull {self.model}") from exc
            raise EmbeddingError(f"Ollama HTTP {exc.code}: {detail or exc.reason}") from exc
        except urllib.error.URLError as exc:
            raise EmbeddingError(f"Ollama unreachable at {self.host} ({exc.reason})", offline=True) from exc
        except (TimeoutError, ConnectionError, OSError) as exc:
            raise EmbeddingError(f"Ollama unreachable at {self.host} ({exc})", offline=True) from exc
        try:
            return json.loads(body.decode())
        except ValueError as exc:
            raise EmbeddingError("Ollama returned invalid JSON") from exc

    # ------------------------------------------------------------------ api
    def _prefix(self, text: str, kind: str) -> str:
        if "nomic" in self.model:
            return ("search_query: " if kind == "query" else "search_document: ") + text
        return text

    def embed(self, text: str, kind: str = "document") -> list[float]:
        """Embed one text. *kind* is ``document`` or ``query``. Raises EmbeddingError."""
        text = text.strip()[:MAX_INPUT_CHARS]
        if not text:
            raise EmbeddingError("cannot embed empty text")
        if kind == "query":
            with self._lock:
                hit = self._query_cache.get(text)
                if hit is not None:
                    self._query_cache.move_to_end(text)
                    return hit
        result = self._request("/api/embeddings", {"model": self.model, "prompt": self._prefix(text, kind)})
        vec = result.get("embedding")
        if not isinstance(vec, list) or not vec:
            raise EmbeddingError(result.get("error") or "Ollama returned no embedding")
        self._set_status("online", self.model)
        if kind == "query":
            with self._lock:
                self._query_cache[text] = vec
                if len(self._query_cache) > 256:
                    self._query_cache.popitem(last=False)
        return vec

    def embed_many(self, texts: list[str], kind: str = "document", batch_size: int = 32) -> list[list[float]]:
        """Embed many texts. Uses Ollama's batch endpoint (/api/embed, Ollama >= 0.3) which is
        several times faster than one request per chunk; falls back to /api/embeddings."""
        texts = [t.strip()[:MAX_INPUT_CHARS] for t in texts]
        if any(not t for t in texts):
            raise EmbeddingError("cannot embed empty text")
        if self._batch_supported is not False:
            try:
                out: list[list[float]] = []
                for i in range(0, len(texts), batch_size):
                    batch = texts[i:i + batch_size]
                    res = self._request("/api/embed", {"model": self.model, "truncate": True,
                                                       "input": [self._prefix(t, kind) for t in batch]})
                    embs = res.get("embeddings")
                    if not isinstance(embs, list) or len(embs) != len(batch):
                        raise EmbeddingError(res.get("error") or "invalid batch response")
                    out.extend(embs)
                self._batch_supported = True
                self._set_status("online", self.model)
                return out
            except EmbeddingError as exc:
                if exc.offline or "not installed" in str(exc) or self._batch_supported:
                    raise
                log.info("Ollama has no /api/embed (%s); using /api/embeddings", exc)
                self._batch_supported = False
        return [self.embed(t, kind) for t in texts]

    def check(self) -> tuple[str, str]:
        """Probe Ollama. Returns (state, detail); state is online | offline | no-model."""
        try:
            tags = self._request("/api/tags", timeout=2.5)
        except EmbeddingError as exc:
            return self._set_status("offline" if exc.offline else "error", str(exc))
        names = {m.get("name", "") for m in tags.get("models", []) if isinstance(m, dict)}
        wanted = self.model if ":" in self.model else f"{self.model}:latest"
        if wanted in names or self.model in names:
            return self._set_status("online", self.model)
        return self._set_status("no-model", f"run: ollama pull {self.model}")

    def is_available(self) -> bool:
        return self.check()[0] == "online"

    def _set_status(self, state: str, detail: str) -> tuple[str, str]:
        self._status = (state, detail)
        self._status_time = time.monotonic()
        return self._status

    @property
    def status(self) -> tuple[str, str]:
        """Last known status without doing any network I/O."""
        return self._status
