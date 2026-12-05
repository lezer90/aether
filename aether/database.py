"""ChromaDB-backed semantic index.

One collection per embedding model (``aether_<model>``) so switching models can
never mix vectors of different dimensions. Each chunk stores metadata::

    path, name, line, category (code|notes|pdf|clipboard), source_type,
    mtime, size, chunk, timestamp

Unchanged files (same mtime + size + chunking settings) are skipped on re-index.
If Ollama is offline, :meth:`AetherDB.search` falls back to a literal text match
so the app stays useful.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field

from aether import parser
from aether.embedder import EmbeddingError, OllamaEmbedder

log = logging.getLogger(__name__)

CATEGORIES = ("code", "notes", "pdf", "clipboard")


@dataclass
class SearchResult:
    id: str
    text: str
    path: str
    line: int
    category: str
    source_type: str
    score: float | None          # 0..1 relevance; None for keyword fallback matches
    timestamp: float = 0.0
    extra: dict = field(default_factory=dict)

    @property
    def title(self) -> str:
        if self.category == "clipboard":
            first = next((ln.strip() for ln in self.text.splitlines() if ln.strip()), "")
            return first[:80] or "(clipboard)"
        return os.path.basename(self.path) or self.path


@dataclass
class IndexOutcome:
    path: str
    status: str                  # indexed | unchanged | skipped | removed | failed
    chunks: int = 0
    error: str = ""


class DatabaseError(Exception):
    pass


def _file_key(path: str) -> str:
    return hashlib.sha1(path.encode("utf-8", "surrogateescape")).hexdigest()[:16]


def _collection_name(model: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", model).strip("-_").lower() or "default"
    return f"aether_{slug}"[:60]


class AetherDB:
    def __init__(self, chroma_path: str, embedder: OllamaEmbedder, chunk_size: int = 800,
                 chunk_overlap: int = 100, max_file_bytes: int = 2 * 1024 * 1024,
                 max_pdf_bytes: int = 50 * 1024 * 1024, client=None, batch_size: int = 32):
        self.embedder = embedder
        self.chunk_size = chunk_size
        self.chunk_overlap = chunk_overlap
        self.max_file_bytes = max_file_bytes
        self.max_pdf_bytes = max_pdf_bytes
        self.batch_size = batch_size
        self._write_lock = threading.RLock()
        os.makedirs(chroma_path, exist_ok=True)
        if client is None:
            try:
                import chromadb
                from chromadb.config import Settings
            except ImportError as exc:  # pragma: no cover - depends on the environment
                raise DatabaseError("chromadb is not installed: pip install chromadb") from exc
            client = chromadb.PersistentClient(path=chroma_path,
                                               settings=Settings(anonymized_telemetry=False))
        self.client = client
        self.collection = client.get_or_create_collection(
            name=_collection_name(embedder.model),
            metadata={"hnsw:space": "cosine", "embed_model": embedder.model},
        )

    @classmethod
    def from_config(cls, cfg, embedder: OllamaEmbedder | None = None) -> "AetherDB":
        embedder = embedder or OllamaEmbedder(cfg.ollama_host, cfg.embed_model, cfg.request_timeout_s)
        return cls(cfg.chroma_path, embedder, cfg.chunk_size, cfg.chunk_overlap,
                   int(cfg.max_file_size_mb * 1024 * 1024), int(cfg.max_pdf_size_mb * 1024 * 1024),
                   batch_size=cfg.embed_batch_size)

    def close(self) -> None:
        """Release the Chroma client so another process (the background service) can own the index."""
        try:
            clear = getattr(self.client, "clear_system_cache", None)
            if clear:
                clear()
        except Exception:  # noqa: BLE001
            log.debug("clear_system_cache failed", exc_info=True)

    # ------------------------------------------------------------------ helpers
    def _settings_sig(self) -> str:
        return f"{self.chunk_size}/{self.chunk_overlap}"

    def _existing_meta(self, path: str) -> dict | None:
        res = self.collection.get(where={"path": path}, limit=1, include=["metadatas"])
        metas = res.get("metadatas") or []
        return metas[0] if metas else None

    def count(self) -> int:
        try:
            return self.collection.count()
        except Exception as exc:  # noqa: BLE001 - chroma raises many types
            log.warning("count failed: %s", exc)
            return 0

    def is_indexed(self, path: str) -> bool:
        return self._existing_meta(os.path.abspath(path)) is not None

    # ------------------------------------------------------------------ files
    def upsert_file(self, path: str, force: bool = False) -> IndexOutcome:
        """Parse, embed and store *path*. Unchanged files are skipped unless *force*.

        Raises :class:`EmbeddingError` if Ollama is offline (so callers can retry later);
        all other problems are reported in the returned outcome.
        """
        path = os.path.abspath(path)
        category = parser.classify(path)
        if category is None:
            return IndexOutcome(path, "skipped", error="unsupported type")
        try:
            st = os.stat(path)
        except FileNotFoundError:
            self.delete_file(path)
            return IndexOutcome(path, "removed")
        except OSError as exc:
            return IndexOutcome(path, "failed", error=exc.strerror or str(exc))

        if not force:
            meta = self._existing_meta(path)
            if meta and meta.get("mtime") == st.st_mtime and meta.get("size") == st.st_size \
                    and meta.get("settings") == self._settings_sig():
                return IndexOutcome(path, "unchanged")

        try:
            chunks = parser.parse_file(path, self.chunk_size, self.chunk_overlap,
                                       self.max_file_bytes, self.max_pdf_bytes)
        except parser.ParseError as exc:
            return IndexOutcome(path, "failed", error=str(exc))
        if not chunks:
            self.delete_file(path)  # became empty/binary: drop stale chunks
            return IndexOutcome(path, "skipped", error="empty, binary or too large")

        # Embed before touching the DB so an Ollama outage never leaves a file half-indexed.
        embeddings = self.embedder.embed_many([c["text"] for c in chunks], "document", self.batch_size)

        key = _file_key(path)
        now = time.time()
        ids, metas, docs = [], [], []
        for i, c in enumerate(chunks):
            ids.append(f"{key}:{i}")
            docs.append(c["text"])
            metas.append({
                "path": path, "name": os.path.basename(path), "line": int(c["line"]),
                "category": category, "source_type": c["source_type"], "mtime": st.st_mtime,
                "size": st.st_size, "chunk": i, "timestamp": now, "settings": self._settings_sig(),
            })
        with self._write_lock:
            self.collection.delete(where={"path": path})
            self.collection.upsert(ids=ids, embeddings=embeddings, documents=docs, metadatas=metas)
        return IndexOutcome(path, "indexed", chunks=len(chunks))

    def delete_file(self, path: str) -> None:
        path = os.path.abspath(path)
        with self._write_lock:
            self.collection.delete(where={"path": path})

    def indexed_paths(self, page: int = 2000) -> set[str]:
        """All file paths currently in the index (clipboard entries excluded)."""
        paths: set[str] = set()
        offset = 0
        while True:
            res = self.collection.get(where={"category": {"$ne": "clipboard"}}, include=["metadatas"],
                                      limit=page, offset=offset)
            metas = res.get("metadatas") or []
            for m in metas:
                if m and m.get("path"):
                    paths.add(m["path"])
            if len(metas) < page:
                return paths
            offset += page

    def prune_missing(self, roots: list[str] | None = None) -> int:
        """Remove files that no longer exist (or are outside *roots*). Returns count removed."""
        removed = 0
        for path in self.indexed_paths():
            outside = roots is not None and not any(
                path == r or path.startswith(r.rstrip(os.sep) + os.sep) for r in roots)
            if outside or not os.path.exists(path):
                self.delete_file(path)
                removed += 1
        return removed

    # ------------------------------------------------------------------ clipboard
    def upsert_clipboard_entry(self, text: str, timestamp: float | None = None,
                               max_chars: int = 20000) -> str | None:
        """Index a clipboard snippet. Re-copying the same text just refreshes its timestamp.

        Returns the entry id, or None if the text is empty. Raises EmbeddingError if offline.
        """
        text = text.strip()
        if not text:
            return None
        text = text[:max_chars]
        timestamp = timestamp or time.time()
        digest = hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()[:20]
        entry_id = f"clip:{digest}"
        kind = "code" if parser.looks_like_code(text) else "text"
        existing = self.collection.get(ids=[entry_id], include=["metadatas"])
        if existing.get("ids"):
            meta = dict(existing["metadatas"][0])
            meta["timestamp"] = timestamp
            with self._write_lock:
                self.collection.update(ids=[entry_id], metadatas=[meta])
            return entry_id
        embedding = self.embedder.embed(text, "document")
        meta = {"path": "", "name": "clipboard", "line": 1, "category": "clipboard",
                "source_type": kind, "mtime": timestamp, "size": len(text), "chunk": 0,
                "timestamp": timestamp, "settings": ""}
        with self._write_lock:
            self.collection.upsert(ids=[entry_id], embeddings=[embedding], documents=[text], metadatas=[meta])
        return entry_id

    def clipboard_history(self, limit: int = 200) -> list[SearchResult]:
        """Most recent clipboard entries, newest first (no embedding needed)."""
        res = self.collection.get(where={"category": "clipboard"}, include=["documents", "metadatas"])
        items = self._rows(res, score=None)
        items.sort(key=lambda r: r.timestamp, reverse=True)
        return items[:limit]

    def trim_clipboard(self, max_entries: int) -> int:
        res = self.collection.get(where={"category": "clipboard"}, include=["metadatas"])
        rows = sorted(zip(res.get("ids") or [], res.get("metadatas") or []),
                      key=lambda x: x[1].get("timestamp", 0), reverse=True)
        stale = [i for i, _ in rows[max_entries:]]
        if stale:
            with self._write_lock:
                self.collection.delete(ids=stale)
        return len(stale)

    def delete_entry(self, entry_id: str) -> None:
        with self._write_lock:
            self.collection.delete(ids=[entry_id])

    # ------------------------------------------------------------------ search
    @staticmethod
    def _where(category_filter) -> dict | None:
        if not category_filter:
            return None
        cats = [category_filter] if isinstance(category_filter, str) else list(category_filter)
        cats = [c for c in cats if c in CATEGORIES]
        if not cats:
            return None
        return {"category": cats[0]} if len(cats) == 1 else {"category": {"$in": cats}}

    @staticmethod
    def _rows(res: dict, score) -> list[SearchResult]:
        out = []
        ids = res.get("ids") or []
        docs = res.get("documents") or [""] * len(ids)
        metas = res.get("metadatas") or [{}] * len(ids)
        for i, entry_id in enumerate(ids):
            m = metas[i] or {}
            out.append(SearchResult(
                id=entry_id, text=docs[i] or "", path=m.get("path", ""), line=int(m.get("line", 1) or 1),
                category=m.get("category", ""), source_type=m.get("source_type", ""),
                score=score, timestamp=float(m.get("timestamp", 0) or 0), extra=dict(m),
            ))
        return out

    def search(self, query: str, category_filter=None, limit: int = 10) -> list[SearchResult]:
        """Semantic search. *category_filter* is a category name or a list of them.

        Results are ranked by cosine similarity (score 0..1). Several chunks of the same
        file are collapsed to the best one. If Ollama is offline a keyword search is used
        and every result has ``score=None``.
        """
        query = query.strip()
        if not query:
            return []
        where = self._where(category_filter)
        total = self.count()
        if total == 0:
            return []
        try:
            vec = self.embedder.embed(query, "query")
        except EmbeddingError as exc:
            log.info("semantic search unavailable (%s); using keyword search", exc)
            return self.keyword_search(query, category_filter, limit)
        n = min(total, max(limit * 3, limit + 10))  # over-fetch, then collapse per file
        kwargs = {"query_embeddings": [vec], "n_results": n,
                  "include": ["documents", "metadatas", "distances"]}
        if where:
            kwargs["where"] = where
        res = self.collection.query(**kwargs)
        flat = {k: (v[0] if v else []) for k, v in res.items() if k in ("ids", "documents", "metadatas", "distances")}
        rows = self._rows(flat, score=None)
        for row, dist in zip(rows, flat.get("distances") or []):
            row.score = max(0.0, min(1.0, 1.0 - float(dist)))
        rows.sort(key=lambda r: r.score or 0, reverse=True)
        seen: set[str] = set()
        out: list[SearchResult] = []
        for r in rows:
            key = r.path or r.id
            if key in seen:
                continue
            seen.add(key)
            out.append(r)
            if len(out) >= limit:
                break
        return out

    def keyword_search(self, query: str, category_filter=None, limit: int = 10) -> list[SearchResult]:
        kwargs = {"where_document": {"$contains": query}, "include": ["documents", "metadatas"],
                  "limit": limit * 4}
        where = self._where(category_filter)
        if where:
            kwargs["where"] = where
        try:
            res = self.collection.get(**kwargs)
        except Exception as exc:  # noqa: BLE001
            log.warning("keyword search failed: %s", exc)
            return []
        rows = self._rows(res, score=None)
        seen: set[str] = set()
        out = []
        for r in sorted(rows, key=lambda r: r.timestamp, reverse=True):
            key = r.path or r.id
            if key not in seen:
                seen.add(key)
                out.append(r)
        return out[:limit]
