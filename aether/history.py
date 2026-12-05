"""Filesystem-agnostic time-travel snapshots and cross-reboot SQLite undo stack."""

from __future__ import annotations

import contextlib
import datetime as _dt
import difflib
import hashlib
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import tarfile
import threading
import time
from dataclasses import dataclass, field

from aether import fileops, trash

log = logging.getLogger(__name__)

SKIP_SNAPSHOT_DIRS = {".git", "node_modules", "__pycache__", "venv", ".venv", ".cache", "target"}


def _data_dir() -> str:
    base = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    d = os.path.join(base, "aether")
    os.makedirs(d, exist_ok=True)
    return d


def history_root() -> str:
    d = os.path.join(_data_dir(), "history")
    os.makedirs(d, exist_ok=True)
    return d


def undo_db_path() -> str:
    return os.path.join(_data_dir(), "undo.db")


# =========================================================================== filesystem detection


def detect_filesystem(path: str) -> str:
    """Detect underlying filesystem type (e.g. 'btrfs', 'zfs', 'ext4', 'xfs', 'tmpfs')."""
    target = os.path.realpath(path)
    best_mp = ""
    best_fs = ""
    try:
        with open("/proc/mounts", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) < 3:
                    continue
                mp = parts[1].replace("\\040", " ")
                fstype = parts[2].lower()
                if (target == mp or target.startswith(mp.rstrip("/") + "/")) and len(mp) >= len(best_mp):
                    best_mp = mp
                    best_fs = fstype
    except OSError:
        pass
    if best_fs:
        return best_fs
    try:
        out = subprocess.run(["stat", "-f", "-c", "%T", target], capture_output=True, text=True, timeout=1.5)
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip().lower()
    except (OSError, subprocess.SubprocessError):
        pass
    return "unknown"


# =========================================================================== time-travel snapshots


@dataclass
class Snapshot:
    id: str
    dir_path: str
    timestamp: float
    fs_type: str
    backend: str          # btrfs | zfs | shadow
    storage_path: str
    size_bytes: int
    file_count: int
    label: str = ""
    manifest: dict[str, tuple[int, float]] = field(default_factory=dict)  # rel -> (size, mtime)

    @property
    def time_label(self) -> str:
        return _dt.datetime.fromtimestamp(self.timestamp).strftime("%Y-%m-%d %H:%M:%S")


@dataclass
class SnapshotDiff:
    added: list[str]      # present in current dir, not in snapshot
    removed: list[str]    # present in snapshot, missing in current dir
    modified: list[str]   # present in both, size/mtime differs


class TimeTravelStore:
    """Unified Btrfs/ZFS + compressed shadow store directory snapshots."""

    def __init__(self, max_mb: int = 512, max_snapshots: int = 20):
        self.max_bytes = max(32, int(max_mb)) * 1024 * 1024
        self.max_snapshots = max(1, int(max_snapshots))
        self._lock = threading.Lock()

    def _dir_bucket(self, dir_path: str) -> str:
        key = hashlib.sha1(os.path.realpath(dir_path).encode("utf-8", "replace")).hexdigest()[:16]
        d = os.path.join(history_root(), key)
        os.makedirs(d, exist_ok=True)
        return d

    def _meta_file(self, bucket: str) -> str:
        return os.path.join(bucket, "snapshots.json")

    def _load_meta(self, bucket: str) -> list[dict]:
        p = self._meta_file(bucket)
        try:
            with open(p, encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, list) else []
        except (OSError, ValueError):
            return []

    def _save_meta(self, bucket: str, rows: list[dict]) -> None:
        p = self._meta_file(bucket)
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(rows, fh, indent=2)
        os.replace(tmp, p)

    @staticmethod
    def _scan_manifest(dir_path: str) -> dict[str, tuple[int, float]]:
        manifest: dict[str, tuple[int, float]] = {}
        root = os.path.abspath(dir_path)
        for cur, dnames, fnames in os.walk(root):
            dnames[:] = [d for d in dnames if d not in SKIP_SNAPSHOT_DIRS]
            for fn in fnames:
                full = os.path.join(cur, fn)
                rel = os.path.relpath(full, root).replace(os.sep, "/")
                try:
                    st = os.lstat(full)
                    manifest[rel] = (int(st.st_size), round(float(st.st_mtime), 3))
                except OSError:
                    pass
        return manifest

    def create_snapshot(self, dir_path: str, label: str = "") -> Snapshot:
        dir_path = os.path.abspath(dir_path)
        if not os.path.isdir(dir_path):
            raise FileNotFoundError(f"Not a directory: {dir_path}")
        with self._lock:
            fs_type = detect_filesystem(dir_path)
            ts = time.time()
            snap_id = f"{int(ts * 1000)}"
            bucket = self._dir_bucket(dir_path)
            manifest = self._scan_manifest(dir_path)

            backend = "shadow"
            storage_path = ""
            size_bytes = 0

            if fs_type == "btrfs" and shutil.which("btrfs"):
                btrfs_target = os.path.join(bucket, f"btrfs-{snap_id}")
                try:
                    proc = subprocess.run(
                        ["btrfs", "subvolume", "snapshot", "-r", dir_path, btrfs_target],
                        capture_output=True, text=True, timeout=10.0,
                    )
                    if proc.returncode == 0 and os.path.isdir(btrfs_target):
                        backend = "btrfs"
                        storage_path = btrfs_target
                except (OSError, subprocess.SubprocessError):
                    pass

            if backend == "shadow" and fs_type == "zfs" and shutil.which("zfs"):
                ds = self._zfs_dataset_for(dir_path)
                if ds:
                    zfs_name = f"{ds}@aether-{snap_id}"
                    try:
                        proc = subprocess.run(["zfs", "snapshot", zfs_name],
                                              capture_output=True, text=True, timeout=10.0)
                        if proc.returncode == 0:
                            backend = "zfs"
                            storage_path = zfs_name
                    except (OSError, subprocess.SubprocessError):
                        pass

            if backend == "shadow":
                storage_path = self._write_shadow_archive(dir_path, bucket, snap_id)
                try:
                    size_bytes = os.path.getsize(storage_path)
                except OSError:
                    size_bytes = 0

            snap = Snapshot(
                id=snap_id,
                dir_path=dir_path,
                timestamp=ts,
                fs_type=fs_type,
                backend=backend,
                storage_path=storage_path,
                size_bytes=size_bytes,
                file_count=len(manifest),
                label=label or f"Snapshot ({backend})",
                manifest=manifest,
            )
            rows = self._load_meta(bucket)
            rows.append({
                "id": snap.id,
                "dir_path": snap.dir_path,
                "timestamp": snap.timestamp,
                "fs_type": snap.fs_type,
                "backend": snap.backend,
                "storage_path": snap.storage_path,
                "size_bytes": snap.size_bytes,
                "file_count": snap.file_count,
                "label": snap.label,
                "manifest": manifest,
            })
            self._save_meta(bucket, rows)
            self._enforce_retention()
            return snap

    @staticmethod
    def _zfs_dataset_for(dir_path: str) -> str:
        try:
            proc = subprocess.run(["zfs", "list", "-H", "-o", "name,mountpoint"],
                                  capture_output=True, text=True, timeout=2.0)
            if proc.returncode != 0:
                return ""
            real = os.path.realpath(dir_path)
            best_mp, best_ds = "", ""
            for line in proc.stdout.splitlines():
                parts = line.split("\t")
                if len(parts) == 2:
                    ds, mp = parts
                    if (real == mp or real.startswith(mp.rstrip("/") + "/")) and len(mp) >= len(best_mp):
                        best_mp, best_ds = mp, ds
            return best_ds if best_mp == real else ""
        except (OSError, subprocess.SubprocessError):
            return ""

    @staticmethod
    def _write_shadow_archive(dir_path: str, bucket: str, snap_id: str) -> str:
        if shutil.which("tar") and shutil.which("zstd"):
            out = os.path.join(bucket, f"{snap_id}.tar.zst")
            excludes = [f"--exclude={d}" for d in sorted(SKIP_SNAPSHOT_DIRS)]
            proc = subprocess.run(
                ["tar", "--zstd", *excludes, "-cf", out, "-C", dir_path, "."],
                capture_output=True, text=True, timeout=60.0,
            )
            if proc.returncode == 0 and os.path.exists(out):
                return out
        out = os.path.join(bucket, f"{snap_id}.tar.gz")
        with tarfile.open(out, "w:gz") as tf:
            for cur, dnames, fnames in os.walk(dir_path):
                dnames[:] = [d for d in dnames if d not in SKIP_SNAPSHOT_DIRS]
                for fn in fnames:
                    full = os.path.join(cur, fn)
                    rel = os.path.relpath(full, dir_path)
                    try:
                        tf.add(full, arcname=rel, recursive=False)
                    except OSError:
                        pass
        return out

    def list_snapshots(self, dir_path: str) -> list[Snapshot]:
        bucket = self._dir_bucket(dir_path)
        rows = self._load_meta(bucket)
        out: list[Snapshot] = []
        for r in rows:
            storage = r.get("storage_path", "")
            backend = r.get("backend", "shadow")
            if backend == "shadow" and not os.path.exists(storage):
                continue
            if backend == "btrfs" and not os.path.isdir(storage):
                continue
            manifest = {k: (int(v[0]), float(v[1])) for k, v in (r.get("manifest") or {}).items()}
            out.append(Snapshot(
                id=r["id"],
                dir_path=r["dir_path"],
                timestamp=float(r["timestamp"]),
                fs_type=r.get("fs_type", "unknown"),
                backend=backend,
                storage_path=storage,
                size_bytes=int(r.get("size_bytes", 0)),
                file_count=int(r.get("file_count", len(manifest))),
                label=r.get("label", ""),
                manifest=manifest,
            ))
        out.sort(key=lambda s: s.timestamp)
        return out

    def diff_snapshot(self, snap: Snapshot, dir_path: str | None = None) -> SnapshotDiff:
        target = os.path.abspath(dir_path or snap.dir_path)
        current = self._scan_manifest(target)
        snap_keys = set(snap.manifest.keys())
        cur_keys = set(current.keys())
        added = sorted(cur_keys - snap_keys)
        removed = sorted(snap_keys - cur_keys)
        modified = sorted(
            k for k in (snap_keys & cur_keys)
            if snap.manifest[k][0] != current[k][0] or abs(snap.manifest[k][1] - current[k][1]) > 1.0
        )
        return SnapshotDiff(added=added, removed=removed, modified=modified)

    def restore_snapshot(self, snap: Snapshot, target_dir: str | None = None) -> int:
        dest = os.path.abspath(target_dir or snap.dir_path)
        os.makedirs(dest, exist_ok=True)
        restored = 0
        if snap.backend == "btrfs" and os.path.isdir(snap.storage_path):
            for cur, dnames, fnames in os.walk(snap.storage_path):
                dnames[:] = [d for d in dnames if d not in SKIP_SNAPSHOT_DIRS]
                rel_dir = os.path.relpath(cur, snap.storage_path)
                dst_dir = dest if rel_dir == "." else os.path.join(dest, rel_dir)
                os.makedirs(dst_dir, exist_ok=True)
                for fn in fnames:
                    shutil.copy2(os.path.join(cur, fn), os.path.join(dst_dir, fn))
                    restored += 1
            return restored

        if snap.backend == "zfs" and shutil.which("zfs"):
            # ZFS snapshots are mounted under .zfs/snapshot/<name>
            snap_short = snap.storage_path.split("@", 1)[-1]
            zfs_dir = os.path.join(dest, ".zfs", "snapshot", snap_short)
            if os.path.isdir(zfs_dir):
                for cur, dnames, fnames in os.walk(zfs_dir):
                    dnames[:] = [d for d in dnames if d not in SKIP_SNAPSHOT_DIRS]
                    rel_dir = os.path.relpath(cur, zfs_dir)
                    dst_dir = dest if rel_dir == "." else os.path.join(dest, rel_dir)
                    os.makedirs(dst_dir, exist_ok=True)
                    for fn in fnames:
                        shutil.copy2(os.path.join(cur, fn), os.path.join(dst_dir, fn))
                        restored += 1
                return restored

        # Shadow archive restore
        if snap.storage_path.endswith(".tar.zst") and shutil.which("tar") and shutil.which("zstd"):
            proc = subprocess.run(
                ["tar", "--zstd", "-xf", snap.storage_path, "-C", dest],
                capture_output=True, text=True, timeout=60.0,
            )
            if proc.returncode != 0:
                raise OSError(proc.stderr.strip() or "Failed to restore tar.zst snapshot")
            return snap.file_count
        with tarfile.open(snap.storage_path, "r:*") as tf:
            members = tf.getmembers()
            for m in members:
                if os.path.isabs(m.name) or ".." in m.name.split("/"):
                    continue
                try:
                    tf.extract(m, dest, set_attrs=True, filter="data")
                except TypeError:
                    tf.extract(m, dest, set_attrs=True)
                if m.isfile():
                    restored += 1
        return restored

    def _enforce_retention(self) -> None:
        root = history_root()
        all_items: list[tuple[float, str, dict, list[dict]]] = []
        total_bytes = 0
        for bucket_name in os.listdir(root):
            bucket = os.path.join(root, bucket_name)
            if not os.path.isdir(bucket):
                continue
            rows = self._load_meta(bucket)
            for row in rows:
                all_items.append((float(row.get("timestamp", 0)), bucket, row, rows))
                total_bytes += int(row.get("size_bytes", 0))

        # Per-bucket snapshot count cap
        changed_buckets: dict[str, list[dict]] = {}
        for bucket_name in os.listdir(root):
            bucket = os.path.join(root, bucket_name)
            if not os.path.isdir(bucket):
                continue
            rows = self._load_meta(bucket)
            rows.sort(key=lambda r: float(r.get("timestamp", 0)))
            while len(rows) > self.max_snapshots:
                old = rows.pop(0)
                self._delete_storage(old)
                total_bytes -= int(old.get("size_bytes", 0))
                changed_buckets[bucket] = rows

        # Global disk cap across all shadow stores
        if total_bytes > self.max_bytes:
            flat: list[tuple[float, str, dict]] = []
            for bucket_name in os.listdir(root):
                bucket = os.path.join(root, bucket_name)
                if not os.path.isdir(bucket):
                    continue
                rows = changed_buckets.get(bucket)
                if rows is None:
                    rows = self._load_meta(bucket)
                    changed_buckets[bucket] = rows
                for r in rows:
                    flat.append((float(r.get("timestamp", 0)), bucket, r))
            flat.sort(key=lambda x: x[0])
            for _ts, bucket, row in flat:
                if total_bytes <= self.max_bytes:
                    break
                rows = changed_buckets[bucket]
                if row in rows:
                    rows.remove(row)
                    self._delete_storage(row)
                    total_bytes -= int(row.get("size_bytes", 0))

        for bucket, rows in changed_buckets.items():
            self._save_meta(bucket, rows)

    @staticmethod
    def _delete_storage(row: dict) -> None:
        backend = row.get("backend", "shadow")
        sp = row.get("storage_path", "")
        if not sp:
            return
        if backend == "btrfs" and os.path.isdir(sp) and shutil.which("btrfs"):
            subprocess.run(["btrfs", "subvolume", "delete", sp], capture_output=True)
        elif backend == "shadow" and os.path.exists(sp):
            try:
                os.unlink(sp)
            except OSError:
                pass


# =========================================================================== persistent SQLite undo stack


@dataclass
class UndoEntry:
    id: int
    timestamp: float
    label: str
    kind: str
    record: fileops.UndoRecord
    diff_preview: str


def _build_diff_preview(rec: fileops.UndoRecord) -> str:
    lines: list[str] = [f"Operation: {rec.label} ({rec.kind})"]
    for before, after in rec.pairs[:25]:
        lines.append(f"  {after}  -->  {before}")
    if len(rec.pairs) > 25:
        lines.append(f"  ... and {len(rec.pairs) - 25} more moved/renamed items")
    for tr in rec.trash_records[:25]:
        lines.append(f"  Restore from trash: {tr.original}")
    if len(rec.trash_records) > 25:
        lines.append(f"  ... and {len(rec.trash_records) - 25} more trashed items")
    for path in rec.created[:25]:
        lines.append(f"  Move created item to Trash: {path}")
    if len(rec.created) > 25:
        lines.append(f"  ... and {len(rec.created) - 25} more created items")
    # If pairs have two existing text files, include unified diff snippet
    if len(rec.pairs) == 1:
        b, a = rec.pairs[0]
        if os.path.isfile(b) and os.path.isfile(a):
            try:
                if os.path.getsize(b) < 64 * 1024 and os.path.getsize(a) < 64 * 1024:
                    with open(b, encoding="utf-8", errors="ignore") as f1, \
                         open(a, encoding="utf-8", errors="ignore") as f2:
                        diff = list(difflib.unified_diff(
                            f2.readlines()[:80], f1.readlines()[:80],
                            fromfile=os.path.basename(a), tofile=os.path.basename(b),
                        ))
                    if diff:
                        lines.append("")
                        lines.extend(ln.rstrip("\n") for ln in diff[:40])
            except OSError:
                pass
    return "\n".join(lines)


class PersistentUndoDB:
    """SQLite-backed cross-reboot undo history."""

    def __init__(self, db_path: str | None = None, max_entries: int = 100):
        self.db_path = db_path or undo_db_path()
        self.max_entries = max_entries
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        self._lock = threading.Lock()
        self._init_schema()

    @contextlib.contextmanager
    def _connect(self):
        conn = sqlite3.connect(self.db_path)
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS undo_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp REAL NOT NULL,
                    label TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    diff_preview TEXT NOT NULL,
                    undone INTEGER NOT NULL DEFAULT 0
                )
            """)

    def push(self, rec: fileops.UndoRecord) -> int:
        payload = {
            "label": rec.label,
            "kind": rec.kind,
            "pairs": rec.pairs,
            "created": rec.created,
            "trash_records": [
                {"trashed": tr.trashed, "info": tr.info, "original": tr.original}
                for tr in rec.trash_records
            ],
        }
        diff_preview = _build_diff_preview(rec)
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO undo_log (timestamp, label, kind, payload_json, diff_preview, undone) "
                "VALUES (?, ?, ?, ?, ?, 0)",
                (time.time(), rec.label, rec.kind, json.dumps(payload), diff_preview),
            )
            conn.execute(
                "DELETE FROM undo_log WHERE id NOT IN "
                "(SELECT id FROM undo_log ORDER BY id DESC LIMIT ?)",
                (self.max_entries,),
            )
            return int(cur.lastrowid)

    @staticmethod
    def _decode_row(row) -> UndoEntry:
        entry_id, ts, label, kind, payload_json, diff_preview = row
        data = json.loads(payload_json)
        trash_recs = [
            trash.TrashRecord(trashed=t["trashed"], info=t["info"], original=t["original"])
            for t in data.get("trash_records", [])
        ]
        rec = fileops.UndoRecord(
            label=data["label"],
            kind=data["kind"],
            pairs=[tuple(p) for p in data.get("pairs", [])],
            trash_records=trash_recs,
            created=list(data.get("created", [])),
        )
        return UndoEntry(
            id=entry_id,
            timestamp=float(ts),
            label=label,
            kind=kind,
            record=rec,
            diff_preview=diff_preview,
        )

    def peek_latest(self) -> UndoEntry | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT id, timestamp, label, kind, payload_json, diff_preview "
                "FROM undo_log WHERE undone = 0 ORDER BY id DESC LIMIT 1"
            ).fetchone()
        return self._decode_row(row) if row else None

    def list_pending(self, limit: int = 30) -> list[UndoEntry]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT id, timestamp, label, kind, payload_json, diff_preview "
                "FROM undo_log WHERE undone = 0 ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [self._decode_row(r) for r in rows]

    def mark_undone(self, entry_id: int) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("UPDATE undo_log SET undone = 1 WHERE id = ?", (entry_id,))
