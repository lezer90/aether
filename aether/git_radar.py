"""Git branch/status inspection and Import Radar for safe code refactoring."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field

CODE_EXTS = {
    ".py", ".pyi", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx",
    ".rs", ".go", ".c", ".h", ".cpp", ".hpp", ".cc", ".hh",
}
SKIP_DIRS = {
    ".git", "node_modules", "__pycache__", "venv", ".venv", ".tox",
    ".mypy_cache", ".pytest_cache", "dist", "build", "target", ".cache",
}


@dataclass
class GitStatusInfo:
    root: str = ""
    branch: str = ""
    dirty_count: int = 0
    # abs_path -> short badge ('M', 'A', 'U', 'D', 'R', '?')
    file_badges: dict[str, str] = field(default_factory=dict)
    # abs_dir -> summary badge ('M', 'A', 'U', '?')
    dir_badges: dict[str, str] = field(default_factory=dict)
    fetched_at: float = 0.0


@dataclass(frozen=True)
class ImportHit:
    importer: str
    line: int
    statement: str
    target: str


_CACHE_LOCK = threading.Lock()
_CACHE: dict[str, GitStatusInfo] = {}
_CACHE_TTL = 2.0


def find_repo_root(path: str) -> str:
    cur = os.path.abspath(path)
    if os.path.isfile(cur):
        cur = os.path.dirname(cur)
    while cur:
        if os.path.exists(os.path.join(cur, ".git")):
            return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return ""


def _short_badge(xy: str) -> str:
    if xy == "??":
        return "?"
    if "U" in xy or xy in ("AA", "DD"):
        return "U"
    x, y = xy[0], xy[1] if len(xy) > 1 else " "
    if "A" in (x, y):
        return "A"
    if "R" in (x, y):
        return "R"
    if "D" in (x, y):
        return "D"
    if "M" in (x, y):
        return "M"
    return "M"


def inspect_git(path: str, force: bool = False) -> GitStatusInfo:
    """Return Git branch & status badges for *path* (safe to call from worker threads)."""
    if not path or not shutil.which("git"):
        return GitStatusInfo()
    root = find_repo_root(path)
    if not root:
        return GitStatusInfo()
    now = time.monotonic()
    with _CACHE_LOCK:
        cached = _CACHE.get(root)
        if cached is not None and not force and (now - cached.fetched_at) < _CACHE_TTL:
            return cached

    branch = ""
    try:
        br = subprocess.run(
            ["git", "-C", root, "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True, text=True, timeout=2.0,
        )
        if br.returncode == 0:
            branch = br.stdout.strip()
            if branch == "HEAD":
                sha = subprocess.run(
                    ["git", "-C", root, "rev-parse", "--short", "HEAD"],
                    capture_output=True, text=True, timeout=2.0,
                )
                branch = sha.stdout.strip() or "detached"
    except (OSError, subprocess.SubprocessError):
        return GitStatusInfo()

    file_badges: dict[str, str] = {}
    dir_badges: dict[str, str] = {}
    dirty = 0
    try:
        st = subprocess.run(
            ["git", "-C", root, "status", "--porcelain=v1", "-z"],
            capture_output=True, timeout=3.0,
        )
        if st.returncode == 0:
            tokens = st.stdout.split(b"\0")
            i = 0
            while i < len(tokens):
                entry = tokens[i].decode("utf-8", "replace")
                i += 1
                if len(entry) < 4:
                    continue
                xy = entry[:2]
                rel = entry[3:]
                if xy[0] in ("R", "C") and i < len(tokens):
                    # -z emits new path first, then old path
                    i += 1
                badge = _short_badge(xy)
                abs_p = os.path.normpath(os.path.join(root, rel))
                file_badges[abs_p] = badge
                dirty += 1
                d = os.path.dirname(abs_p)
                while d and (d == root or d.startswith(root + os.sep)):
                    prev = dir_badges.get(d)
                    if prev is None or (badge in ("U", "M") and prev == "?"):
                        dir_badges[d] = badge
                    if d == root:
                        break
                    d = os.path.dirname(d)
    except (OSError, subprocess.SubprocessError):
        pass

    info = GitStatusInfo(
        root=root,
        branch=branch,
        dirty_count=dirty,
        file_badges=file_badges,
        dir_badges=dir_badges,
        fetched_at=time.monotonic(),
    )
    with _CACHE_LOCK:
        _CACHE[root] = info
    return info


def invalidate_git(path: str) -> None:
    root = find_repo_root(path)
    if root:
        with _CACHE_LOCK:
            _CACHE.pop(root, None)


# =========================================================================== Import Radar


def _project_root_for(paths: list[str]) -> str:
    if not paths:
        return ""
    first = os.path.abspath(paths[0])
    git_root = find_repo_root(first)
    if git_root:
        return git_root
    cur = first if os.path.isdir(first) else os.path.dirname(first)
    markers = ("pyproject.toml", "setup.py", "package.json", "Cargo.toml", "go.mod")
    while cur:
        if any(os.path.exists(os.path.join(cur, m)) for m in markers):
            return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return os.path.dirname(first)


def _target_patterns(target_path: str, root: str) -> list[re.Pattern[str]]:
    name = os.path.basename(target_path)
    stem, ext = os.path.splitext(name)
    if ext.lower() not in CODE_EXTS:
        return []
    rel = os.path.relpath(target_path, root).replace(os.sep, "/")
    rel_no_ext = rel[: -len(ext)] if rel.endswith(ext) else rel
    pats: list[re.Pattern[str]] = []
    if ext in (".py", ".pyi"):
        mod_dots = rel_no_ext.replace("/", ".")
        if mod_dots.endswith(".__init__"):
            mod_dots = mod_dots[: -len(".__init__")]
        parts = [p for p in mod_dots.split(".") if p]
        candidates = {stem, mod_dots}
        if len(parts) >= 2:
            candidates.add(".".join(parts[-2:]))
        for cand in sorted(candidates, key=len, reverse=True):
            if not cand or cand == "__init__":
                continue
            esc = re.escape(cand)
            pats.append(re.compile(rf"^\s*(?:from\s+{esc}(?:\.|\s+import)|import\s+(?:[\w\.]+\s*,\s*)*{esc}\b)"))
        # Also match `from pkg import stem`
        if len(parts) >= 2:
            parent_mod = ".".join(parts[:-1])
            pats.append(re.compile(rf"^\s*from\s+{re.escape(parent_mod)}\s+import\s+.*\b{re.escape(stem)}\b"))
    elif ext in (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx"):
        esc = re.escape(stem)
        pats.append(re.compile(rf"""(?:from\s+['"][^'"]*/{esc}(?:\.[a-z]+)?['"]|require\(\s*['"][^'"]*/{esc}(?:\.[a-z]+)?['"]\s*\))"""))
    elif ext == ".rs":
        esc = re.escape(stem)
        pats.append(re.compile(rf"^\s*(?:pub\s+)?(?:mod\s+{esc}\b|use\s+(?:crate|super|self)::(?:[\w:]+::)?{esc}\b)"))
    elif ext in (".c", ".h", ".cpp", ".hpp", ".cc", ".hh"):
        pats.append(re.compile(rf'^\s*#\s*include\s+[<"](?:[^>"]*/)?{re.escape(name)}[>"]'))
    return pats


def find_importers(paths: list[str], max_files: int = 2500, max_hits: int = 50) -> list[ImportHit]:
    """Scan the project around *paths* and return files that import any of those code files."""
    code_targets = [os.path.abspath(p) for p in paths if os.path.splitext(p)[1].lower() in CODE_EXTS]
    if not code_targets:
        return []
    root = _project_root_for(code_targets)
    if not root or not os.path.isdir(root):
        return []
    target_pats: list[tuple[str, list[re.Pattern[str]]]] = []
    for t in code_targets:
        pats = _target_patterns(t, root)
        if pats:
            target_pats.append((t, pats))
    if not target_pats:
        return []

    target_set = set(code_targets)
    hits: list[ImportHit] = []
    scanned = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
        for fname in filenames:
            if os.path.splitext(fname)[1].lower() not in CODE_EXTS:
                continue
            full = os.path.abspath(os.path.join(dirpath, fname))
            if full in target_set:
                continue
            scanned += 1
            if scanned > max_files:
                return hits
            try:
                if os.path.getsize(full) > 512 * 1024:
                    continue
                with open(full, encoding="utf-8", errors="ignore") as fh:
                    for lineno, line in enumerate(fh, 1):
                        for target_path, pats in target_pats:
                            if any(p.search(line) for p in pats):
                                hits.append(ImportHit(full, lineno, line.strip()[:120], target_path))
                                if len(hits) >= max_hits:
                                    return hits
                                break
            except OSError:
                continue
    return hits
