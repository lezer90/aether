"""Create and extract archives.

ZIP and tar (gz/bz2/xz) use the standard library; everything else (7z, rar, zst, iso,
cab, ...) is delegated to ``bsdtar`` (libarchive, part of every Arch install) or ``7z``.
Extraction always refuses entries that would escape the target folder.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
import zipfile
from dataclasses import dataclass

from aether.fileops import Cancelled, Job, unique_name

EXTRACTABLE = (".zip", ".jar", ".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz", ".tar.zst",
               ".tzst", ".7z", ".rar", ".gz", ".xz", ".bz2", ".zst", ".iso", ".cab", ".apk", ".deb", ".rpm",
               ".cpio", ".lzma", ".lz4", ".pkg.tar.zst", ".whl", ".epub", ".xpi", ".crx")
FORMATS = {  # label -> extension
    "ZIP (.zip)": ".zip",
    "Tar gzip (.tar.gz)": ".tar.gz",
    "Tar xz (.tar.xz)": ".tar.xz",
    "Tar zstd (.tar.zst)": ".tar.zst",
    "7-Zip (.7z)": ".7z",
}


class ArchiveError(Exception):
    pass


def is_archive(path: str) -> bool:
    return path.lower().endswith(EXTRACTABLE)


def archive_stem(path: str) -> str:
    name = os.path.basename(path)
    low = name.lower()
    for ext in sorted(EXTRACTABLE, key=len, reverse=True):
        if low.endswith(ext) and len(name) > len(ext):
            return name[: -len(ext)]
    return os.path.splitext(name)[0]


def _safe_target(root: str, member: str) -> str:
    target = os.path.realpath(os.path.join(root, member))
    if not (target == os.path.realpath(root) or target.startswith(os.path.realpath(root) + os.sep)):
        raise ArchiveError(f"Unsafe path in archive: {member}")
    return target


def available_formats() -> dict[str, str]:
    out = {}
    for label, ext in FORMATS.items():
        if ext == ".tar.zst" and not (shutil.which("zstd") and shutil.which("tar")):
            continue
        if ext == ".7z" and not shutil.which("7z"):
            continue
        out[label] = ext
    return out


# =========================================================================== extract


def extract(archive: str, dest_parent: str, job: Job | None = None, own_folder: bool = True) -> str:
    """Extract into ``dest_parent/<archive name>/`` (or directly). Returns the output folder."""
    if own_folder:
        out = os.path.join(dest_parent, unique_name(dest_parent, archive_stem(archive)))
    else:
        out = dest_parent
    os.makedirs(out, exist_ok=True)
    low = archive.lower()
    try:
        if low.endswith((".zip", ".jar", ".whl", ".apk", ".epub", ".xpi")) and zipfile.is_zipfile(archive):
            _extract_zip(archive, out, job)
        elif any(low.endswith(e) for e in (".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz")):
            _extract_tar(archive, out, job)
        else:
            _extract_external(archive, out)
    except Cancelled:
        raise
    except (OSError, zipfile.BadZipFile, tarfile.TarError, EOFError) as exc:
        raise ArchiveError(f"{os.path.basename(archive)}: {exc}") from exc
    if own_folder:
        out = _flatten_single_folder(out)
    return out


def _flatten_single_folder(out: str) -> str:
    """archive.zip containing just 'archive/' -> avoid archive/archive/."""
    try:
        entries = os.listdir(out)
    except OSError:
        return out
    if len(entries) == 1:
        inner = os.path.join(out, entries[0])
        if os.path.isdir(inner) and not os.path.islink(inner):
            parent = os.path.dirname(out)
            final = os.path.join(parent, entries[0])
            if not os.path.lexists(final) or final == out:
                tmp = out + ".aether-tmp"
                os.rename(inner, tmp)
                os.rmdir(out)
                final = final if not os.path.lexists(final) else out
                os.rename(tmp, final)
                return final
    return out


def _extract_zip(archive: str, out: str, job: Job | None) -> None:
    with zipfile.ZipFile(archive) as zf:
        infos = zf.infolist()
        if job:
            job.total_bytes = sum(i.file_size for i in infos)
        for info in infos:
            if job:
                job.check()
                job.current = info.filename
            _safe_target(out, info.filename)
            zf.extract(info, out)
            mode = (info.external_attr >> 16) & 0o777
            if mode and not info.is_dir():
                try:
                    os.chmod(os.path.join(out, info.filename), mode)
                except OSError:
                    pass
            if job:
                job.done_bytes += info.file_size


def _extract_tar(archive: str, out: str, job: Job | None) -> None:
    with tarfile.open(archive) as tf:
        members = tf.getmembers()
        if job:
            job.total_bytes = sum(m.size for m in members)
        for m in members:
            if job:
                job.check()
                job.current = m.name
            _safe_target(out, m.name)
            if m.issym() or m.islnk():
                _safe_target(out, os.path.join(os.path.dirname(m.name), m.linkname))
            try:
                tf.extract(m, out, set_attrs=True, filter="data")
            except TypeError:  # Python < 3.12 has no filter argument
                tf.extract(m, out, set_attrs=True)
            if job:
                job.done_bytes += m.size


def _extract_external(archive: str, out: str) -> None:
    if shutil.which("bsdtar"):
        argv = ["bsdtar", "-xf", archive, "-C", out]
    elif shutil.which("7z"):
        argv = ["7z", "x", "-y", f"-o{out}", archive]
    else:
        raise ArchiveError("Install libarchive (bsdtar) or 7zip to extract this format")
    proc = subprocess.run(argv, capture_output=True, text=True)
    if proc.returncode != 0:
        raise ArchiveError((proc.stderr or proc.stdout).strip().splitlines()[-1] if (proc.stderr or proc.stdout)
                           else "extraction failed")


# =========================================================================== compress


def compress(paths: list[str], archive: str, job: Job | None = None) -> str:
    """Create *archive* from *paths* (relative to their common parent)."""
    if os.path.lexists(archive):
        raise ArchiveError(f"{os.path.basename(archive)} already exists")
    base = os.path.dirname(os.path.commonpath([os.path.abspath(p) for p in paths]) + os.sep) \
        if len(paths) > 1 else os.path.dirname(os.path.abspath(paths[0]))
    low = archive.lower()
    tmp = archive + ".aether-part"
    files: list[tuple[str, str]] = []
    for p in paths:
        p = os.path.abspath(p)
        if os.path.isdir(p) and not os.path.islink(p):
            files.append((p, os.path.relpath(p, base)))
            for root, dirs, fnames in os.walk(p):
                for n in dirs + fnames:
                    full = os.path.join(root, n)
                    files.append((full, os.path.relpath(full, base)))
        else:
            files.append((p, os.path.relpath(p, base)))
    if job:
        job.total_bytes = sum(os.lstat(f).st_size for f, _ in files if os.path.isfile(f) and not os.path.islink(f))
    try:
        if low.endswith(".zip"):
            with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
                for full, rel in files:
                    if job:
                        job.check()
                        job.current = rel
                    zf.write(full, rel)
                    if job and os.path.isfile(full):
                        job.done_bytes += os.path.getsize(full)
        elif low.endswith((".tar.gz", ".tar.xz", ".tar.bz2", ".tar")):
            mode = {"gz": "w:gz", "xz": "w:xz", "bz2": "w:bz2"}.get(low.rsplit(".", 1)[-1], "w")
            with tarfile.open(tmp, mode) as tf:
                for full, rel in files:
                    if job:
                        job.check()
                        job.current = rel
                    tf.add(full, rel, recursive=False)
                    if job and os.path.isfile(full) and not os.path.islink(full):
                        job.done_bytes += os.path.getsize(full)
        elif low.endswith(".tar.zst"):
            rels = [os.path.relpath(os.path.abspath(p), base) for p in paths]
            proc = subprocess.run(["tar", "--zstd", "-cf", tmp, "-C", base, "--", *rels],
                                  capture_output=True, text=True)
            if proc.returncode != 0:
                raise ArchiveError(proc.stderr.strip() or "tar failed")
        elif low.endswith(".7z"):
            rels = [os.path.relpath(os.path.abspath(p), base) for p in paths]
            proc = subprocess.run(["7z", "a", "-t7z", tmp, *rels], cwd=base, capture_output=True, text=True)
            if proc.returncode != 0:
                raise ArchiveError(proc.stderr.strip() or "7z failed")
        else:
            raise ArchiveError("Unsupported archive format")
        os.replace(tmp, archive)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return archive


# =========================================================================== virtual archive browsing

ARCHIVE_URI_PREFIX = "archive://"
BROWSABLE_ARCHIVES = (
    ".zip", ".jar", ".whl", ".apk", ".epub", ".xpi", ".crx",
    ".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz",
    ".tar.zst", ".tzst", ".pkg.tar.zst", ".rar", ".7z",
)


@dataclass(frozen=True)
class ArchiveEntry:
    name: str
    inner_path: str
    is_dir: bool
    size: int = 0
    mtime: float = 0.0


_LIST_CACHE_LOCK = threading.Lock()
_LIST_CACHE: dict[tuple[str, int, int], list[ArchiveEntry]] = {}


def is_browsable_archive(path: str) -> bool:
    return path.lower().endswith(BROWSABLE_ARCHIVES)


def make_archive_uri(archive_path: str, inner_path: str = "") -> str:
    arc = os.path.abspath(archive_path)
    inner = inner_path.strip("/")
    return f"{ARCHIVE_URI_PREFIX}{arc}#{inner}" if inner else f"{ARCHIVE_URI_PREFIX}{arc}"


def parse_archive_uri(uri: str) -> tuple[str, str] | None:
    if not uri.startswith(ARCHIVE_URI_PREFIX):
        return None
    body = uri[len(ARCHIVE_URI_PREFIX):]
    if "#" in body:
        arc, inner = body.split("#", 1)
        return os.path.abspath(arc), inner.strip("/")
    return os.path.abspath(body), ""


def _norm_inner(p: str) -> str:
    p = p.replace("\\", "/").strip("/")
    parts = [seg for seg in p.split("/") if seg and seg != "."]
    if any(seg == ".." for seg in parts):
        return ""
    return "/".join(parts)


def list_archive(archive_path: str) -> list[ArchiveEntry]:
    """Return all entries in *archive_path* (cached by path + mtime + size)."""
    arc = os.path.abspath(archive_path)
    st = os.stat(arc)
    key = (arc, int(st.st_mtime_ns), int(st.st_size))
    with _LIST_CACHE_LOCK:
        cached = _LIST_CACHE.get(key)
        if cached is not None:
            return cached

    low = arc.lower()
    entries: list[ArchiveEntry] = []
    if low.endswith((".zip", ".jar", ".whl", ".apk", ".epub", ".xpi", ".crx")) and zipfile.is_zipfile(arc):
        with zipfile.ZipFile(arc) as zf:
            for info in zf.infolist():
                inner = _norm_inner(info.filename)
                if not inner:
                    continue
                try:
                    dt = _dt.datetime(*info.date_time)
                    mt = dt.timestamp()
                except (ValueError, OverflowError):
                    mt = 0.0
                entries.append(ArchiveEntry(
                    name=inner.rsplit("/", 1)[-1],
                    inner_path=inner,
                    is_dir=info.is_dir(),
                    size=0 if info.is_dir() else int(info.file_size),
                    mtime=mt,
                ))
    elif any(low.endswith(e) for e in (".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz")):
        with tarfile.open(arc) as tf:
            for m in tf.getmembers():
                inner = _norm_inner(m.name)
                if not inner:
                    continue
                entries.append(ArchiveEntry(
                    name=inner.rsplit("/", 1)[-1],
                    inner_path=inner,
                    is_dir=m.isdir(),
                    size=0 if m.isdir() else int(m.size),
                    mtime=float(m.mtime or 0.0),
                ))
    else:
        entries = _list_external(arc)

    with _LIST_CACHE_LOCK:
        if len(_LIST_CACHE) > 24:
            _LIST_CACHE.clear()
        _LIST_CACHE[key] = entries
    return entries


def _list_external(arc: str) -> list[ArchiveEntry]:
    low = arc.lower()
    if low.endswith((".tar.zst", ".tzst", ".pkg.tar.zst")) and shutil.which("tar") and shutil.which("zstd"):
        proc = subprocess.run(["tar", "--zstd", "-tvf", arc], capture_output=True, text=True)
        if proc.returncode == 0:
            return _parse_tar_tvf(proc.stdout)
    if shutil.which("7z"):
        proc = subprocess.run(["7z", "l", "-slt", arc], capture_output=True, text=True)
        if proc.returncode == 0:
            parsed = _parse_7z_slt(proc.stdout)
            if parsed:
                return parsed
    if shutil.which("bsdtar"):
        proc = subprocess.run(["bsdtar", "-tvf", arc], capture_output=True, text=True)
        if proc.returncode == 0:
            return _parse_tar_tvf(proc.stdout)
    if low.endswith(".rar") and shutil.which("unrar"):
        proc = subprocess.run(["unrar", "lb", arc], capture_output=True, text=True)
        if proc.returncode == 0:
            out: list[ArchiveEntry] = []
            for ln in proc.stdout.splitlines():
                inner = _norm_inner(ln)
                if inner:
                    out.append(ArchiveEntry(inner.rsplit("/", 1)[-1], inner, ln.rstrip().endswith("/")))
            return out
    raise ArchiveError(f"Cannot browse {os.path.basename(arc)}: no compatible backend found")


def _parse_7z_slt(output: str) -> list[ArchiveEntry]:
    entries: list[ArchiveEntry] = []
    cur: dict[str, str] = {}
    in_body = False
    for raw in output.splitlines():
        line = raw.strip()
        if line == "----------":
            in_body = True
            cur = {}
            continue
        if not in_body:
            continue
        if not line:
            if "Path" in cur:
                inner = _norm_inner(cur["Path"])
                if inner:
                    is_dir = cur.get("Folder") == "+" or cur.get("Attributes", "").startswith("D")
                    try:
                        size = int(cur.get("Size") or 0)
                    except ValueError:
                        size = 0
                    mt = 0.0
                    if cur.get("Modified"):
                        try:
                            mt = _dt.datetime.fromisoformat(cur["Modified"][:19]).timestamp()
                        except ValueError:
                            pass
                    entries.append(ArchiveEntry(inner.rsplit("/", 1)[-1], inner, is_dir, 0 if is_dir else size, mt))
            cur = {}
            continue
        if " = " in line:
            k, v = line.split(" = ", 1)
            cur[k.strip()] = v.strip()
    if "Path" in cur:
        inner = _norm_inner(cur["Path"])
        if inner:
            is_dir = cur.get("Folder") == "+"
            try:
                size = int(cur.get("Size") or 0)
            except ValueError:
                size = 0
            entries.append(ArchiveEntry(inner.rsplit("/", 1)[-1], inner, is_dir, 0 if is_dir else size, 0.0))
    return entries


_TAR_TVF_RE = re.compile(r"^([dlcbps-])\S+\s+\S+\s+(\d+)\s+(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})\s+(.+)$")


def _parse_tar_tvf(output: str) -> list[ArchiveEntry]:
    out: list[ArchiveEntry] = []
    for line in output.splitlines():
        m = _TAR_TVF_RE.match(line.strip())
        if m:
            ftype, sz, ts, raw_path = m.groups()
            raw_path = raw_path.split(" -> ", 1)[0]
            inner = _norm_inner(raw_path)
            if not inner:
                continue
            try:
                mt = _dt.datetime.strptime(ts, "%Y-%m-%d %H:%M").timestamp()
            except ValueError:
                mt = 0.0
            is_dir = ftype == "d" or raw_path.endswith("/")
            out.append(ArchiveEntry(inner.rsplit("/", 1)[-1], inner, is_dir, 0 if is_dir else int(sz), mt))
        else:
            parts = line.split(None, 8)
            if len(parts) >= 9:
                inner = _norm_inner(parts[8].split(" -> ", 1)[0])
                if inner:
                    is_dir = parts[0].startswith("d")
                    size = int(parts[4]) if parts[4].isdigit() else 0
                    out.append(ArchiveEntry(inner.rsplit("/", 1)[-1], inner, is_dir, 0 if is_dir else size, 0.0))
    return out


def list_archive_dir(archive_path: str, inner_dir: str = "") -> list[ArchiveEntry]:
    """Return immediate children inside *inner_dir* of *archive_path* (synthesizing missing folders)."""
    prefix = _norm_inner(inner_dir)
    entries = list_archive(archive_path)
    by_name: dict[str, ArchiveEntry] = {}
    for e in entries:
        if prefix:
            if not e.inner_path.startswith(prefix + "/"):
                continue
            rel = e.inner_path[len(prefix) + 1:]
        else:
            rel = e.inner_path
        if not rel:
            continue
        if "/" in rel:
            child_name = rel.split("/", 1)[0]
            child_inner = f"{prefix}/{child_name}" if prefix else child_name
            if child_name not in by_name:
                by_name[child_name] = ArchiveEntry(child_name, child_inner, True, 0, e.mtime)
        else:
            prev = by_name.get(rel)
            if prev is None or (e.is_dir and not prev.is_dir) or (not e.is_dir and prev.size == 0):
                by_name[rel] = e
    return sorted(by_name.values(), key=lambda e: (not e.is_dir, e.name.lower()))


def read_archive_member(archive_path: str, inner_path: str, max_bytes: int = 512 * 1024) -> bytes:
    """Read up to *max_bytes* of a file inside an archive."""
    arc = os.path.abspath(archive_path)
    inner = _norm_inner(inner_path)
    if not inner:
        return b""
    low = arc.lower()
    if low.endswith((".zip", ".jar", ".whl", ".apk", ".epub", ".xpi", ".crx")) and zipfile.is_zipfile(arc):
        with zipfile.ZipFile(arc) as zf:
            for name in (inner, inner_path):
                try:
                    with zf.open(name, "r") as fh:
                        return fh.read(max_bytes)
                except KeyError:
                    continue
    elif any(low.endswith(e) for e in (".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz")):
        with tarfile.open(arc) as tf:
            for m in tf.getmembers():
                if _norm_inner(m.name) == inner and m.isfile():
                    fh = tf.extractfile(m)
                    return fh.read(max_bytes) if fh else b""
    tmp_path = extract_member_temp(arc, inner)
    if tmp_path and os.path.isfile(tmp_path):
        with open(tmp_path, "rb") as fh:
            return fh.read(max_bytes)
    return b""


def extract_member(archive_path: str, inner_path: str, dest_dir: str) -> str:
    """Extract a single file or directory from *archive_path* into *dest_dir*. Returns extracted path."""
    arc = os.path.abspath(archive_path)
    inner = _norm_inner(inner_path)
    if not inner:
        raise ArchiveError("Empty archive member path")
    os.makedirs(dest_dir, exist_ok=True)
    name = os.path.basename(inner)
    target_name = unique_name(dest_dir, name)
    final_path = os.path.join(dest_dir, target_name)
    low = arc.lower()

    if low.endswith((".zip", ".jar", ".whl", ".apk", ".epub", ".xpi", ".crx")) and zipfile.is_zipfile(arc):
        with zipfile.ZipFile(arc) as zf:
            members = [i for i in zf.infolist()
                       if _norm_inner(i.filename) == inner or _norm_inner(i.filename).startswith(inner + "/")]
            if not members:
                raise ArchiveError(f"{inner} not found in archive")
            if len(members) == 1 and not members[0].is_dir():
                _safe_target(dest_dir, target_name)
                with zf.open(members[0], "r") as src, open(final_path, "wb") as dst:
                    shutil.copyfileobj(src, dst)
                return final_path
            with tempfile.TemporaryDirectory(prefix="aether-arc-") as tmp:
                for info in members:
                    _safe_target(tmp, info.filename)
                    zf.extract(info, tmp)
                extracted = os.path.join(tmp, inner)
                if not os.path.exists(extracted):
                    raise ArchiveError(f"{inner} could not be extracted")
                shutil.move(extracted, final_path)
                return final_path

    if any(low.endswith(e) for e in (".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz")):
        with tarfile.open(arc) as tf:
            members = [m for m in tf.getmembers()
                       if _norm_inner(m.name) == inner or _norm_inner(m.name).startswith(inner + "/")]
            if not members:
                raise ArchiveError(f"{inner} not found in archive")
            with tempfile.TemporaryDirectory(prefix="aether-arc-") as tmp:
                for m in members:
                    _safe_target(tmp, m.name)
                    try:
                        tf.extract(m, tmp, set_attrs=True, filter="data")
                    except TypeError:
                        tf.extract(m, tmp, set_attrs=True)
                extracted = os.path.join(tmp, inner)
                if not os.path.exists(extracted):
                    raise ArchiveError(f"{inner} could not be extracted")
                shutil.move(extracted, final_path)
                return final_path

    with tempfile.TemporaryDirectory(prefix="aether-arc-") as tmp:
        _extract_external_member(arc, inner, tmp)
        extracted = os.path.join(tmp, inner)
        if not os.path.exists(extracted):
            # Some tools strip leading dirs or extract basename
            cand = os.path.join(tmp, name)
            extracted = cand if os.path.exists(cand) else ""
        if not extracted or not os.path.exists(extracted):
            raise ArchiveError(f"{inner} could not be extracted")
        shutil.move(extracted, final_path)
        return final_path


def _extract_external_member(arc: str, inner: str, out_dir: str) -> None:
    low = arc.lower()
    if low.endswith((".tar.zst", ".tzst", ".pkg.tar.zst")) and shutil.which("tar") and shutil.which("zstd"):
        proc = subprocess.run(["tar", "--zstd", "-xf", arc, "-C", out_dir, inner], capture_output=True, text=True)
        if proc.returncode == 0:
            return
    if shutil.which("7z"):
        proc = subprocess.run(["7z", "x", "-y", f"-o{out_dir}", arc, inner], capture_output=True, text=True)
        if proc.returncode == 0:
            return
    if shutil.which("bsdtar"):
        proc = subprocess.run(["bsdtar", "-xf", arc, "-C", out_dir, inner], capture_output=True, text=True)
        if proc.returncode == 0:
            return
    raise ArchiveError("Could not extract member from archive")


def extract_member_temp(archive_path: str, inner_path: str) -> str:
    """Extract a single archive member to a deterministic cache directory for instant preview."""
    arc = os.path.abspath(archive_path)
    inner = _norm_inner(inner_path)
    if not inner:
        return ""
    try:
        st = os.stat(arc)
        key = hashlib.sha1(f"{arc}\0{st.st_mtime_ns}\0{inner}".encode()).hexdigest()[:16]
    except OSError:
        key = hashlib.sha1(f"{arc}\0{inner}".encode()).hexdigest()[:16]
    base_cache = os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"),
                              "aether", "archive-peek", key)
    out_file = os.path.join(base_cache, os.path.basename(inner))
    if os.path.exists(out_file):
        return out_file
    os.makedirs(base_cache, exist_ok=True)
    return extract_member(arc, inner, base_cache)
