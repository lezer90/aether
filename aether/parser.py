"""Multi-format text extraction and line-aware chunking.

Every chunk is a dict ``{"text": str, "line": int, "source_type": str}``:

* ``line`` is the 1-based line where the chunk starts (for PDFs: the page number);
* ``source_type`` is a fine-grained type such as ``python``, ``markdown`` or ``pdf``.

The coarse search category (``code`` / ``notes`` / ``pdf``) comes from :func:`classify`.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Iterator

log = logging.getLogger(__name__)

Chunk = dict  # {"text": str, "line": int, "source_type": str}

CODE_EXTENSIONS: dict[str, str] = {
    ".py": "python", ".pyi": "python", ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript",
    ".jsx": "javascript", ".ts": "typescript", ".tsx": "typescript", ".rs": "rust", ".go": "go",
    ".c": "c", ".h": "c", ".cc": "cpp", ".cpp": "cpp", ".cxx": "cpp", ".hpp": "cpp", ".hh": "cpp",
    ".java": "java", ".kt": "kotlin", ".kts": "kotlin", ".swift": "swift", ".rb": "ruby",
    ".php": "php", ".cs": "csharp", ".scala": "scala", ".lua": "lua", ".zig": "zig", ".nim": "nim",
    ".dart": "dart", ".ex": "elixir", ".exs": "elixir", ".erl": "erlang", ".hs": "haskell",
    ".ml": "ocaml", ".clj": "clojure", ".sh": "shell", ".bash": "shell", ".zsh": "shell",
    ".fish": "shell", ".ps1": "powershell", ".sql": "sql", ".r": "r", ".jl": "julia",
    ".html": "html", ".htm": "html", ".css": "css", ".scss": "scss", ".sass": "sass", ".vue": "vue",
    ".svelte": "svelte", ".json": "json", ".yaml": "yaml", ".yml": "yaml", ".toml": "toml",
    ".ini": "ini", ".cfg": "ini", ".conf": "conf", ".xml": "xml", ".gradle": "gradle",
    ".cmake": "cmake", ".nix": "nix", ".tf": "terraform", ".proto": "protobuf", ".graphql": "graphql",
    ".vim": "vim", ".el": "elisp", ".dockerfile": "docker",
}
CODE_FILENAMES: dict[str, str] = {
    "makefile": "make", "dockerfile": "docker", "containerfile": "docker", "pkgbuild": "shell",
    "justfile": "make", "cmakelists.txt": "cmake", "rakefile": "ruby", "gemfile": "ruby",
    ".bashrc": "shell", ".zshrc": "shell", ".profile": "shell",
}
NOTE_EXTENSIONS: dict[str, str] = {
    ".md": "markdown", ".markdown": "markdown", ".mdx": "markdown", ".txt": "text",
    ".rst": "rst", ".org": "org", ".adoc": "asciidoc", ".tex": "latex",
}
PDF_EXTENSIONS = {".pdf": "pdf"}

SKIP_FILENAMES = {
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "cargo.lock", "poetry.lock", "composer.lock",
    "gemfile.lock", "go.sum", "uv.lock", "flake.lock",
}
SKIP_SUFFIXES = (".min.js", ".min.css", ".map", ".bundle.js")

DEFAULT_IGNORE_DIRS = frozenset({".git", "node_modules", "__pycache__", "venv"})


class ParseError(Exception):
    """Raised when a supported file cannot be read."""


# --------------------------------------------------------------------------- classification


def source_type(path: str) -> str | None:
    name = os.path.basename(path).lower()
    if name in CODE_FILENAMES:
        return CODE_FILENAMES[name]
    ext = os.path.splitext(name)[1]
    return CODE_EXTENSIONS.get(ext) or NOTE_EXTENSIONS.get(ext) or PDF_EXTENSIONS.get(ext)


def classify(path: str) -> str | None:
    """Return the search category (``code``, ``notes``, ``pdf``) or ``None`` if unsupported."""
    name = os.path.basename(path).lower()
    if name in SKIP_FILENAMES or name.endswith(SKIP_SUFFIXES):
        return None
    if name in CODE_FILENAMES:
        return "code"
    ext = os.path.splitext(name)[1]
    if ext in PDF_EXTENSIONS:
        return "pdf"
    if ext in NOTE_EXTENSIONS:
        return "notes"
    if ext in CODE_EXTENSIONS:
        return "code"
    return None


def is_ignored_path(path: str, ignore_dirs: frozenset[str] | set[str], include_hidden: bool = False) -> bool:
    """True if any directory component of *path* is ignored (or hidden, unless allowed)."""
    parts = os.path.normpath(path).split(os.sep)[:-1]
    for part in parts:
        if part in ignore_dirs:
            return True
        if not include_hidden and part.startswith(".") and part not in (".", ".."):
            return True
    return False


def iter_files(root: str, ignore_dirs: frozenset[str] | set[str] = DEFAULT_IGNORE_DIRS,
               include_hidden: bool = False) -> Iterator[str]:
    """Yield indexable files below *root*, pruning ignored directories. Never follows symlinked dirs."""
    for dirpath, dirnames, filenames in os.walk(root, onerror=lambda e: log.debug("walk: %s", e)):
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in ignore_dirs and (include_hidden or not d.startswith("."))
            and not os.path.islink(os.path.join(dirpath, d))
        )
        for name in sorted(filenames):
            path = os.path.join(dirpath, name)
            if classify(path) and not os.path.islink(path):
                yield path


# --------------------------------------------------------------------------- reading


def looks_binary(data: bytes) -> bool:
    if not data:
        return False
    head = data[:8192]
    if b"\0" in head:
        return True
    try:
        head.decode("utf-8")
        return False
    except UnicodeDecodeError as exc:
        return exc.start < len(head) - 4  # a multi-byte char cut at the boundary is fine


def read_text(path: str, max_bytes: int) -> str | None:
    """Read a text file. Returns None for binary, empty or oversized files."""
    try:
        size = os.path.getsize(path)
        if size == 0 or size > max_bytes:
            return None
        with open(path, "rb") as fh:
            data = fh.read(max_bytes + 1)
    except OSError as exc:
        raise ParseError(f"{path}: {exc.strerror or exc}") from exc
    if looks_binary(data):
        return None
    text = data.decode("utf-8", errors="replace")
    if text.startswith("﻿"):
        text = text[1:]
    if not text.strip():
        return None
    return text.replace("\r\n", "\n").replace("\r", "\n")


# --------------------------------------------------------------------------- chunking


def chunk_lines(lines: list[str], first_line: int, chunk_size: int, overlap: int,
                kind: str) -> list[Chunk]:
    """Pack lines into chunks of roughly *chunk_size* characters.

    Chunks break on line boundaries; a single over-long line is hard-split.
    The last lines of each chunk (up to *overlap* characters) are repeated at
    the start of the next one so context is not lost at boundaries.
    """
    # normalise: hard-split very long lines, remember their real line numbers
    items: list[tuple[int, str]] = []
    for i, line in enumerate(lines):
        lineno = first_line + i
        if len(line) <= chunk_size:
            items.append((lineno, line))
        else:
            step = max(1, chunk_size - overlap)
            for start in range(0, len(line), step):
                items.append((lineno, line[start:start + chunk_size]))

    chunks: list[Chunk] = []
    buf: list[tuple[int, str]] = []
    size = 0
    fresh = False  # does buf hold lines not yet emitted in a chunk?

    def flush() -> None:
        # skip leading blank lines so the reported line points at real content
        start = 0
        while start < len(buf) and not buf[start][1].strip():
            start += 1
        body = buf[start:]
        text = "\n".join(t for _, t in body).rstrip()
        if text.strip():
            chunks.append({"text": text, "line": body[0][0], "source_type": kind})

    i = 0
    while i < len(items):
        lineno, text = items[i]
        add = len(text) + 1
        if fresh and size + add > chunk_size:
            flush()
            carry: list[tuple[int, str]] = []
            carried = 0
            for item in reversed(buf):
                if carried + len(item[1]) + 1 > overlap:
                    break
                carry.insert(0, item)
                carried += len(item[1]) + 1
            buf, size, fresh = carry, carried, False
            continue
        buf.append((lineno, text))
        size += add
        fresh = True
        i += 1
    if fresh:
        flush()
    return chunks


_HEADING = re.compile(r"^(#{1,6})\s+\S")
_FRONTMATTER = re.compile(r"\A---\n.*?\n---\n", re.S)


def chunk_markdown(text: str, chunk_size: int, overlap: int, kind: str = "markdown") -> list[Chunk]:
    """Split Markdown/Obsidian notes by heading first, then by size.

    Each chunk of a section is prefixed with its heading trail (``# A > ## B``)
    so the embedding carries the context the chunk lives in.
    """
    offset = 0
    m = _FRONTMATTER.match(text)
    if m:  # keep front-matter out of the semantic chunks, but keep line numbers right
        offset = m.group(0).count("\n")
        text = text[m.end():]
    lines = text.split("\n")
    sections: list[tuple[int, list[str], list[str]]] = []  # (start_idx, trail, lines)
    trail: list[tuple[int, str]] = []
    current: list[str] = []
    start = 0
    in_fence = False
    for idx, line in enumerate(lines):
        if line.lstrip().startswith(("```", "~~~")):
            in_fence = not in_fence
        hm = None if in_fence else _HEADING.match(line)
        if hm:
            if any(s.strip() for s in current):
                sections.append((start, [t for _, t in trail], current))
            level = len(hm.group(1))
            trail = [t for t in trail if t[0] < level] + [(level, line.strip())]
            current, start = [line], idx
        else:
            current.append(line)
    if any(s.strip() for s in current):
        sections.append((start, [t for _, t in trail], current))

    chunks: list[Chunk] = []
    for start_idx, heads, sec_lines in sections:
        context = " > ".join(h.lstrip("#").strip() for h in heads[:-1])
        for ch in chunk_lines(sec_lines, start_idx + 1 + offset, chunk_size, overlap, kind):
            if context:
                ch["text"] = f"[{context}]\n{ch['text']}"
            chunks.append(ch)
    return chunks


def parse_pdf(path: str, chunk_size: int, overlap: int, max_bytes: int) -> list[Chunk]:
    try:
        if os.path.getsize(path) > max_bytes:
            return []
        from pypdf import PdfReader  # imported lazily: optional at import time
        from pypdf.errors import PdfReadError
    except ImportError as exc:
        raise ParseError("pypdf is not installed") from exc
    except OSError as exc:
        raise ParseError(f"{path}: {exc.strerror}") from exc
    chunks: list[Chunk] = []
    try:
        reader = PdfReader(path, strict=False)
        if reader.is_encrypted:
            try:
                reader.decrypt("")
            except Exception as exc:  # noqa: BLE001 - pypdf raises various types
                raise ParseError(f"{os.path.basename(path)}: encrypted PDF") from exc
        for page_no, page in enumerate(reader.pages, start=1):
            try:
                text = page.extract_text() or ""
            except Exception as exc:  # noqa: BLE001 - malformed pages must not kill the file
                log.debug("pdf page %s of %s failed: %s", page_no, path, exc)
                continue
            text = re.sub(r"[ \t]+\n", "\n", text).strip()
            if not text:
                continue
            for ch in chunk_lines(text.split("\n"), 1, chunk_size, overlap, "pdf"):
                ch["line"] = page_no  # for PDFs "line" is the page number
                chunks.append(ch)
    except ParseError:
        raise
    except (PdfReadError, OSError, ValueError, KeyError, TypeError) as exc:
        raise ParseError(f"{os.path.basename(path)}: unreadable PDF ({exc})") from exc
    return chunks


def parse_file(path: str, chunk_size: int = 800, overlap: int = 100,
               max_bytes: int = 2 * 1024 * 1024, max_pdf_bytes: int = 50 * 1024 * 1024) -> list[Chunk]:
    """Extract chunks from *path*. Returns [] for unsupported, binary or empty files.

    Raises :class:`ParseError` only when a supported file exists but cannot be read.
    """
    category = classify(path)
    if category is None:
        return []
    kind = source_type(path) or "text"
    if category == "pdf":
        return parse_pdf(path, chunk_size, overlap, max_pdf_bytes)
    text = read_text(path, max_bytes)
    if text is None:
        return []
    if kind == "markdown":
        return chunk_markdown(text, chunk_size, overlap, kind)
    return chunk_lines(text.split("\n"), 1, chunk_size, overlap, kind)


def chunk_plain_text(text: str, chunk_size: int, overlap: int, kind: str = "clipboard") -> list[Chunk]:
    """Chunk free text (e.g. clipboard contents)."""
    text = text.replace("\r\n", "\n").strip("\n")
    if not text.strip():
        return []
    return chunk_lines(text.split("\n"), 1, chunk_size, overlap, kind)


def looks_like_code(text: str) -> bool:
    """Cheap heuristic used to tag clipboard snippets."""
    signals = (r"[{};]\s*$", r"^\s*(def|class|fn|func|function|import|from|#include|let|const|var|pub|"
               r"return|if|for|while)\b", r"=>|::|->|\$\(|&&|\|\|")
    lines = [ln for ln in text.split("\n") if ln.strip()][:40]
    if not lines:
        return False
    hits = sum(1 for ln in lines if any(re.search(p, ln) for p in signals))
    return hits / len(lines) >= 0.3
