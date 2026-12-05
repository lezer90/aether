"""Test doubles: an in-memory Chroma collection and a local fake Ollama server.

They implement only the API surface Aether uses, with the same semantics, so the
backend can be tested without chromadb, a GPU or a running Ollama.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def _match(meta: dict, where: dict | None) -> bool:
    if not where:
        return True
    for key, cond in where.items():
        if key == "$and":
            if not all(_match(meta, c) for c in cond):
                return False
            continue
        val = meta.get(key)
        if isinstance(cond, dict):
            for op, arg in cond.items():
                if op == "$in" and val not in arg:
                    return False
                if op == "$ne" and val == arg:
                    return False
                if op == "$eq" and val != arg:
                    return False
        elif val != cond:
            return False
    return True


class FakeCollection:
    def __init__(self, name, metadata=None):
        self.name = name
        self.metadata = metadata
        self.rows: dict[str, dict] = {}

    def count(self):
        return len(self.rows)

    def _select(self, ids=None, where=None, where_document=None):
        out = []
        for i, r in self.rows.items():
            if ids is not None and i not in ids:
                continue
            if not _match(r["metadata"], where):
                continue
            if where_document and where_document.get("$contains") not in r["document"]:
                continue
            out.append(i)
        return out

    def get(self, ids=None, where=None, where_document=None, include=None, limit=None, offset=None):
        sel = self._select(ids, where, where_document)
        sel = sel[offset or 0:]
        if limit is not None:
            sel = sel[:limit]
        return {"ids": sel, "documents": [self.rows[i]["document"] for i in sel],
                "metadatas": [self.rows[i]["metadata"] for i in sel]}

    def upsert(self, ids, embeddings, documents, metadatas):
        for meta in metadatas:
            for v in meta.values():
                assert isinstance(v, (str, int, float, bool)), f"chroma rejects metadata value {v!r}"
        for i, e, d, m in zip(ids, embeddings, documents, metadatas):
            self.rows[i] = {"embedding": e, "document": d, "metadata": dict(m)}

    def update(self, ids, metadatas):
        for i, m in zip(ids, metadatas):
            self.rows[i]["metadata"] = dict(m)

    def delete(self, ids=None, where=None):
        for i in self._select(ids, where):
            del self.rows[i]

    def query(self, query_embeddings, n_results, include=None, where=None):
        q = query_embeddings[0]
        scored = []
        for i in self._select(None, where):
            e = self.rows[i]["embedding"]
            dot = sum(a * b for a, b in zip(q, e))
            na = math.sqrt(sum(a * a for a in q)) or 1
            nb = math.sqrt(sum(b * b for b in e)) or 1
            scored.append((1 - dot / (na * nb), i))
        scored.sort()
        sel = scored[:n_results]
        return {"ids": [[i for _, i in sel]], "distances": [[d for d, _ in sel]],
                "documents": [[self.rows[i]["document"] for _, i in sel]],
                "metadatas": [[self.rows[i]["metadata"] for _, i in sel]]}


class FakeClient:
    def __init__(self):
        self.collections = {}

    def get_or_create_collection(self, name, metadata=None):
        return self.collections.setdefault(name, FakeCollection(name, metadata))


DIM = 64


def bow_embedding(text: str) -> list[float]:
    """Deterministic bag-of-words embedding: shared words -> similar vectors."""
    vec = [0.0] * DIM
    for w in re.findall(r"[a-z0-9]+", text.lower()):
        if w in ("search_document", "search_query"):
            continue
        h = int(hashlib.md5(w.encode()).hexdigest(), 16)
        vec[h % DIM] += 1.0
    return vec if any(vec) else [1.0] + [0.0] * (DIM - 1)


class FakeOllama:
    """Minimal /api/embeddings + /api/tags server on a random port."""

    def __init__(self, models=("nomic-embed-text:latest",), batch=True):
        self.models = list(models)
        self.batch = batch
        self.calls = 0
        self.batch_calls = 0
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, obj):
                body = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path == "/api/tags":
                    self._send(200, {"models": [{"name": m} for m in outer.models]})
                else:
                    self._send(404, {"error": "not found"})

            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0))
                req = json.loads(self.rfile.read(n))
                if self.path == "/api/embed" and outer.batch:
                    if req["model"] not in outer.models and req["model"] + ":latest" not in outer.models:
                        return self._send(404, {"error": f"model \"{req['model']}\" not found, try pulling it first"})
                    outer.calls += 1
                    outer.batch_calls += 1
                    return self._send(200, {"embeddings": [bow_embedding(t) for t in req["input"]]})
                if self.path != "/api/embeddings":
                    body = b"404 page not found"
                    self.send_response(404)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if req["model"] not in outer.models and req["model"] + ":latest" not in outer.models:
                    return self._send(404, {"error": f"model \"{req['model']}\" not found, try pulling it first"})
                outer.calls += 1
                self._send(200, {"embedding": bow_embedding(req["prompt"])})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
