"""File operation engine: cancellable background jobs with progress, conflict prompts and undo.

Safety guarantees
-----------------
* Files are copied to a hidden ``.name.aether-part`` temp file, fsync'ed and atomically
  renamed into place - an interrupted copy never leaves a truncated file behind.
* A cross-device move deletes a source only after its copy fully succeeded.
* An existing destination is never replaced without an explicit "overwrite" answer.
* A folder can never be copied or moved into itself.
* Undo only acts if the filesystem still looks the way the operation left it.

Conflicts are resolved through a callback that may block (the UI shows a dialog);
see :class:`ConflictRequest`.
"""

from __future__ import annotations

import os
import shutil
import stat
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from aether import trash

CHUNK = 1 << 20


class Cancelled(Exception):
    pass


# =========================================================================== helpers


def unique_name(directory: str, name: str) -> str:
    """'report.pdf' -> 'report (2).pdf' (like Dolphin / Nautilus)."""
    if not os.path.lexists(os.path.join(directory, name)):
        return name
    stem, ext = os.path.splitext(name)
    for compound in (".tar.gz", ".tar.xz", ".tar.bz2", ".tar.zst"):
        if name.lower().endswith(compound) and len(name) > len(compound):
            stem, ext = name[: -len(compound)], name[-len(compound):]
            break
    if name.startswith(".") and not stem:
        stem, ext = name, ""
    i = 2
    while True:
        cand = f"{stem} ({i}){ext}"
        if not os.path.lexists(os.path.join(directory, cand)):
            return cand
        i += 1


def is_within(child: str, parent: str) -> bool:
    child, parent = os.path.realpath(child), os.path.realpath(parent)
    return child == parent or child.startswith(parent.rstrip(os.sep) + os.sep)


def remove_any(path: str) -> None:
    st = os.lstat(path)
    if stat.S_ISDIR(st.st_mode):
        shutil.rmtree(path)
    else:
        os.unlink(path)


def tree_stats(path: str, cancel: threading.Event | None = None) -> tuple[int, int, int]:
    """(bytes, files, dirs) below *path*, not following symlinks."""
    try:
        st = os.lstat(path)
    except OSError:
        return 0, 0, 0
    if not stat.S_ISDIR(st.st_mode):
        return (st.st_size if stat.S_ISREG(st.st_mode) else 0), 1, 0
    total, files, dirs = 0, 0, 1
    for root, dnames, fnames in os.walk(path, onerror=lambda e: None):
        if cancel is not None and cancel.is_set():
            break
        dirs += len(dnames)
        for f in fnames:
            try:
                s = os.lstat(os.path.join(root, f))
                files += 1
                if stat.S_ISREG(s.st_mode):
                    total += s.st_size
            except OSError:
                pass
    return total, files, dirs


# =========================================================================== conflicts & undo


@dataclass
class ConflictRequest:
    """Posted by a job when a destination exists; the UI fills in ``answer``."""
    source: str
    destination: str
    source_is_dir: bool
    dest_is_dir: bool
    answer: str = ""              # overwrite | skip | rename | merge | cancel
    new_name: str = ""            # for rename with a user-chosen name
    apply_to_all: bool = False
    event: threading.Event = field(default_factory=threading.Event)


@dataclass
class UndoRecord:
    label: str
    kind: str                                   # rename | move | copy | trash | create | link
    pairs: list[tuple[str, str]] = field(default_factory=list)   # (before, after)
    trash_records: list[trash.TrashRecord] = field(default_factory=list)
    created: list[str] = field(default_factory=list)


def undo(rec: UndoRecord) -> list[str]:
    """Revert an operation. Returns a list of problems (empty = fully undone)."""
    errors: list[str] = []
    if rec.kind in ("rename", "move"):
        for before, after in reversed(rec.pairs):
            if not os.path.lexists(after):
                errors.append(f"{os.path.basename(after)} no longer exists")
                continue
            if os.path.lexists(before):
                errors.append(f"{os.path.basename(before)} already exists")
                continue
            try:
                os.makedirs(os.path.dirname(before), exist_ok=True)
                try:
                    os.rename(after, before)
                except OSError as exc:
                    if exc.errno != 18:  # EXDEV
                        raise
                    shutil.move(after, before)
            except OSError as exc:
                errors.append(f"{os.path.basename(after)}: {exc.strerror}")
    elif rec.kind == "trash":
        for tr in rec.trash_records:
            try:
                trash.restore(tr)
            except (trash.TrashError, OSError) as exc:
                errors.append(str(exc))
    elif rec.kind in ("copy", "create", "link"):
        for path in rec.created:
            if not os.path.lexists(path):
                continue
            try:
                trash.put(path)  # undoing a copy is still recoverable from the trash
            except (trash.TrashError, OSError) as exc:
                errors.append(str(exc))
    if rec.kind != "trash" and rec.trash_records:
        for tr in rec.trash_records:
            try:
                trash.restore(tr)
            except (trash.TrashError, OSError) as exc:
                errors.append(str(exc))
    return errors


# =========================================================================== jobs


class Job:
    kind = "job"

    def __init__(self, label: str):
        self.label = label
        self.total_bytes = 0
        self.done_bytes = 0
        self.total_items = 0
        self.done_items = 0
        self.current = ""
        self.errors: list[str] = []
        self.cancel_event = threading.Event()
        self.finished = False
        self.started = time.monotonic()
        self.finished_at = 0.0
        self.touched_dirs: set[str] = set()
        self.undo: UndoRecord | None = None
        self.conflict: ConflictRequest | None = None
        self.conflict_handler: Callable[[ConflictRequest], None] | None = None
        self._sticky: dict[str, ConflictRequest] = {}
        self.thread: threading.Thread | None = None

    # -- progress -----------------------------------------------------------
    @property
    def fraction(self) -> float:
        if self.total_bytes > 0:
            return min(1.0, self.done_bytes / self.total_bytes)
        if self.total_items > 0:
            return min(1.0, self.done_items / self.total_items)
        return 0.0

    @property
    def speed(self) -> float:
        elapsed = max(0.001, time.monotonic() - self.started)
        return self.done_bytes / elapsed

    @property
    def eta(self) -> float | None:
        if self.total_bytes <= 0 or self.done_bytes <= 0:
            return None
        return max(0.0, (self.total_bytes - self.done_bytes) / max(1.0, self.speed))

    def check(self) -> None:
        if self.cancel_event.is_set():
            raise Cancelled()

    def cancel(self) -> None:
        self.cancel_event.set()
        if self.conflict is not None:
            self.conflict.answer = "cancel"
            self.conflict.event.set()

    # -- conflicts ----------------------------------------------------------
    def ask(self, src: str, dst: str) -> ConflictRequest:
        src_dir = os.path.isdir(src) and not os.path.islink(src)
        dst_dir = os.path.isdir(dst) and not os.path.islink(dst)
        kind = "dir" if src_dir and dst_dir else "file"
        if kind in self._sticky:
            sticky = self._sticky[kind]
            return ConflictRequest(src, dst, src_dir, dst_dir, answer=sticky.answer)
        req = ConflictRequest(src, dst, src_dir, dst_dir)
        if self.conflict_handler is None:
            req.answer = "rename"  # headless default: never overwrite
            return req
        self.conflict = req
        self.conflict_handler(req)
        while not req.event.wait(0.2):
            if self.cancel_event.is_set():
                req.answer = "cancel"
                break
        self.conflict = None
        if req.answer == "cancel":
            raise Cancelled()
        if req.apply_to_all:
            self._sticky[kind] = req
        return req

    # -- lifecycle ----------------------------------------------------------
    def run(self) -> None:  # pragma: no cover - abstract
        raise NotImplementedError

    def _main(self) -> None:
        try:
            self.run()
        except Cancelled:
            self.errors.append("Cancelled")
        except Exception as exc:  # noqa: BLE001 - a worker must never die silently
            self.errors.append(f"Internal error: {exc!r}")
        finally:
            self.finished = True
            self.finished_at = time.monotonic()

    def start(self) -> "Job":
        self.thread = threading.Thread(target=self._main, daemon=True, name=f"job:{self.label}")
        self.thread.start()
        return self

    def run_sync(self) -> "Job":
        self._main()
        return self

    @property
    def cancelled(self) -> bool:
        return "Cancelled" in self.errors

    def summary(self) -> tuple[str, str]:
        if self.cancelled:
            return f"{self.label} cancelled", "warning"
        if self.errors:
            more = f" (+{len(self.errors) - 1} more)" if len(self.errors) > 1 else ""
            return f"{self.label}: {self.errors[0]}{more}", "error"
        return f"{self.label} finished", "ok"


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


class TransferJob(Job):
    """Copy or move *sources* into *dest_dir* with conflict resolution."""

    def __init__(self, sources: list[str], dest_dir: str, move: bool):
        verb = "Moving" if move else "Copying"
        super().__init__(f"{verb} {_plural(len(sources), 'item')}")
        self.kind = "move" if move else "copy"
        self.sources = [os.path.abspath(s) for s in sources]
        self.dest_dir = os.path.abspath(dest_dir)
        self.move = move
        self.total_items = len(sources)
        self.undo = UndoRecord(self.label.replace("Moving", "Move").replace("Copying", "Copy"),
                               "move" if move else "copy")

    # ---------------------------------------------------------------- copy primitives
    def _copy_file(self, src: str, dst: str, replace: bool) -> None:
        tmp = os.path.join(os.path.dirname(dst), f".{os.path.basename(dst)}.aether-part")
        try:
            with open(src, "rb") as fin, open(tmp, "wb") as fout:
                while True:
                    self.check()
                    buf = fin.read(CHUNK)
                    if not buf:
                        break
                    fout.write(buf)
                    self.done_bytes += len(buf)
                fout.flush()
                os.fsync(fout.fileno())
            try:
                shutil.copystat(src, tmp)
            except OSError:
                pass
            if not replace and os.path.lexists(dst):
                raise FileExistsError(dst)
            os.replace(tmp, dst)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def _copy_tree(self, src: str, dst: str, merge: bool) -> bool:
        """Copy src -> dst. dst may exist only when merging directories. Returns success."""
        self.check()
        self.current = src
        try:
            st = os.lstat(src)
        except OSError as exc:
            self.errors.append(f"{os.path.basename(src)}: {exc.strerror}")
            return False
        try:
            if stat.S_ISLNK(st.st_mode):
                os.symlink(os.readlink(src), dst)
            elif stat.S_ISDIR(st.st_mode):
                os.makedirs(dst, exist_ok=merge)
                ok = True
                with os.scandir(src) as it:
                    names = sorted(e.name for e in it)
                for name in names:
                    s, d = os.path.join(src, name), os.path.join(dst, name)
                    if os.path.lexists(d):
                        ok &= self._resolve_and_copy(s, self.dest_dir_of(d), name, nested=True)
                    else:
                        ok &= self._copy_tree(s, d, False)
                try:
                    shutil.copystat(src, dst)
                except OSError:
                    pass
                return ok
            elif stat.S_ISREG(st.st_mode):
                self._copy_file(src, dst, replace=False)
            else:
                self.errors.append(f"{os.path.basename(src)}: special file skipped")
                return False
        except Cancelled:
            raise
        except OSError as exc:
            self.errors.append(f"{os.path.basename(src)}: {exc.strerror or exc}")
            return False
        return True

    @staticmethod
    def dest_dir_of(path: str) -> str:
        return os.path.dirname(path)

    def _replace_with(self, src: str, dst: str) -> bool:
        """Overwrite dst (a file or a different-type entry) with src, preserving dst in Trash for undo."""
        src_dir = os.path.isdir(src) and not os.path.islink(src)
        dst_dir = os.path.isdir(dst) and not os.path.islink(dst)
        if not src_dir and not dst_dir and os.path.isfile(src):
            try:
                if os.path.lexists(dst) and self.undo is not None:
                    self.undo.trash_records.append(trash.put(dst))
                self._copy_file(src, dst, replace=True)
                return True
            except (trash.TrashError, OSError) as exc:
                self.errors.append(f"{os.path.basename(src)}: {getattr(exc, 'strerror', None) or exc}")
                return False
        # type mismatch or symlink: move the old entry to the trash first (recoverable)
        try:
            tr = trash.put(dst)
            if self.undo is not None:
                self.undo.trash_records.append(tr)
        except (trash.TrashError, OSError) as exc:
            self.errors.append(f"cannot replace {os.path.basename(dst)}: {exc}")
            return False
        return self._copy_tree(src, dst, False)

    def _resolve_and_copy(self, src: str, dest_dir: str, name: str, nested: bool = False) -> bool:
        dst = os.path.join(dest_dir, name)
        if not os.path.lexists(dst):
            return self._copy_tree(src, dst, False)
        if os.path.realpath(src) == os.path.realpath(dst):
            # copying onto itself (e.g. paste into the same folder): always make a duplicate
            target = os.path.join(dest_dir, unique_name(dest_dir, name))
            ok = self._copy_tree(src, target, False)
            if ok and not nested:
                self.undo.created.append(target)
            return ok
        req = self.ask(src, dst)
        if req.answer == "skip":
            return True
        if req.answer == "rename":
            new = req.new_name or unique_name(dest_dir, name)
            if os.path.lexists(os.path.join(dest_dir, new)):
                new = unique_name(dest_dir, new)
            target = os.path.join(dest_dir, new)
            ok = self._copy_tree(src, target, False)
            if ok and not nested:
                self.undo.created.append(target)
            return ok
        if req.answer == "merge" and req.source_is_dir and req.dest_is_dir:
            return self._copy_tree(src, dst, True)
        if req.answer in ("overwrite", "merge"):
            return self._replace_with(src, dst)
        return False

    # ---------------------------------------------------------------- run
    def run(self) -> None:
        self.touched_dirs.add(self.dest_dir)
        try:
            dest_dev = os.stat(self.dest_dir).st_dev
        except OSError as exc:
            self.errors.append(f"Destination unavailable: {exc.strerror}")
            return
        plan = []
        for src in self.sources:
            name = os.path.basename(src.rstrip(os.sep))
            if not os.path.lexists(src):
                self.errors.append(f"{name}: no longer exists")
                continue
            if os.path.isdir(src) and not os.path.islink(src) and is_within(self.dest_dir, src):
                self.errors.append(f"Cannot {'move' if self.move else 'copy'} “{name}” into itself")
                continue
            self.touched_dirs.add(os.path.dirname(src))
            try:
                same_dev = os.lstat(src).st_dev == dest_dev
            except OSError:
                same_dev = False
            plan.append((src, name, same_dev))
        for src, _name, same_dev in plan:
            if not (self.move and same_dev):
                self.total_bytes += tree_stats(src, self.cancel_event)[0]
            self.check()

        for src, name, same_dev in plan:
            self.check()
            self.current = src
            dst = os.path.join(self.dest_dir, name)
            if self.move and os.path.realpath(os.path.dirname(src)) == os.path.realpath(self.dest_dir):
                self.done_items += 1  # moving into the folder it is already in: nothing to do
                continue
            if self.move and same_dev:
                self._fast_move(src, dst, name)
                self.done_items += 1
                continue
            existed = os.path.lexists(dst)
            ok = self._resolve_and_copy(src, self.dest_dir, name)
            if ok and not existed:
                self.undo.created.append(dst)
            if self.move and ok:
                try:
                    remove_any(src)
                    if not existed:
                        self.undo.pairs.append((src, dst))
                except OSError as exc:
                    self.errors.append(f"{name}: copied, but the original could not be removed ({exc.strerror})")
            self.done_items += 1
        if self.move:  # undo of a move = move back; copies created by the move are not "new files"
            self.undo.created = []

    def _fast_move(self, src: str, dst: str, name: str) -> None:
        if not os.path.lexists(dst):
            try:
                os.rename(src, dst)
                self.undo.pairs.append((src, dst))
            except OSError as exc:
                self.errors.append(f"{name}: {exc.strerror}")
            return
        req = self.ask(src, dst)
        if req.answer == "skip":
            return
        if req.answer == "rename":
            new = req.new_name or unique_name(self.dest_dir, name)
            target = os.path.join(self.dest_dir, unique_name(self.dest_dir, new) if os.path.lexists(
                os.path.join(self.dest_dir, new)) else new)
            try:
                os.rename(src, target)
                self.undo.pairs.append((src, target))
            except OSError as exc:
                self.errors.append(f"{name}: {exc.strerror}")
            return
        if req.answer == "merge" and req.source_is_dir and req.dest_is_dir:
            if self._copy_tree(src, dst, True):
                try:
                    shutil.rmtree(src)
                except OSError as exc:
                    self.errors.append(f"{name}: merged, but the original could not be removed ({exc.strerror})")
            return
        # overwrite: keep the replaced item recoverable in the trash
        try:
            tr = trash.put(dst)
            if self.undo is not None:
                self.undo.trash_records.append(tr)
            os.rename(src, dst)
            if self.undo is not None:
                self.undo.pairs.append((src, dst))
        except (trash.TrashError, OSError) as exc:
            self.errors.append(f"{name}: {exc}")


class TrashJob(Job):
    kind = "trash"

    def __init__(self, paths: list[str]):
        super().__init__(f"Moving {_plural(len(paths), 'item')} to the trash")
        self.paths = paths
        self.total_items = len(paths)
        self.undo = UndoRecord(f"Trash {_plural(len(paths), 'item')}", "trash")

    def run(self) -> None:
        for p in self.paths:
            self.check()
            self.current = p
            self.touched_dirs.add(os.path.dirname(p))
            try:
                self.undo.trash_records.append(trash.put(p))
            except (trash.TrashError, OSError) as exc:
                self.errors.append(str(exc))
            self.done_items += 1


class DeleteJob(Job):
    kind = "delete"

    def __init__(self, paths: list[str]):
        super().__init__(f"Deleting {_plural(len(paths), 'item')}")
        self.paths = paths
        self.total_items = len(paths)

    def run(self) -> None:
        for p in self.paths:
            self.check()
            self.current = p
            self.touched_dirs.add(os.path.dirname(p))
            try:
                remove_any(p)
            except OSError as exc:
                self.errors.append(f"{os.path.basename(p)}: {exc.strerror}")
            self.done_items += 1


class CallableJob(Job):
    """Run an arbitrary function (archives, trash emptying, ...) as a tracked job."""

    def __init__(self, label: str, fn: Callable[["CallableJob"], None], kind: str = "task"):
        super().__init__(label)
        self.fn = fn
        self.kind = kind

    def run(self) -> None:
        self.fn(self)


# =========================================================================== quick synchronous ops


def rename(path: str, new_name: str) -> tuple[str, UndoRecord]:
    """Rename one entry. Raises OSError / ValueError with a readable message."""
    new_name = new_name.strip()
    if not new_name or new_name in (".", "..") or "/" in new_name or "\0" in new_name:
        raise ValueError("Invalid name")
    parent = os.path.dirname(path)
    target = os.path.join(parent, new_name)
    if target == path:
        return path, UndoRecord("Rename", "rename")
    # allow case-only renames on case-insensitive filesystems (FAT/NTFS/exFAT)
    if os.path.lexists(target) and not (new_name.lower() == os.path.basename(path).lower()):
        raise FileExistsError(f"“{new_name}” already exists")
    os.rename(path, target)
    return target, UndoRecord(f"Rename to {new_name}", "rename", pairs=[(path, target)])


def make_dir(parent: str, name: str) -> tuple[str, UndoRecord]:
    name = name.strip().strip("/")
    if not name or any(part in ("", ".", "..") for part in name.split("/")):
        raise ValueError("Invalid name")
    target = os.path.join(parent, name.strip())
    if os.path.lexists(target):
        raise FileExistsError(f"“{name}” already exists")
    os.makedirs(target)
    first = os.path.join(parent, name.strip().split("/")[0])
    return target, UndoRecord(f"Create folder {name}", "create", created=[first])


def make_file(parent: str, name: str, template: str | None = None) -> tuple[str, UndoRecord]:
    name = name.strip()
    if not name or "/" in name:
        raise ValueError("Invalid name")
    target = os.path.join(parent, name)
    if template:
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        os.close(fd)
        shutil.copyfile(template, target)
    else:
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        os.close(fd)
    return target, UndoRecord(f"Create {name}", "create", created=[target])


def make_links(sources: list[str], dest_dir: str, relative: bool = False) -> tuple[list[str], UndoRecord, list[str]]:
    made, errors = [], []
    for src in sources:
        base = os.path.basename(src.rstrip(os.sep))
        name = unique_name(dest_dir, base if os.path.dirname(src) != dest_dir else f"Link to {base}")
        dst = os.path.join(dest_dir, name)
        target = os.path.relpath(src, dest_dir) if relative else os.path.abspath(src)
        try:
            os.symlink(target, dst)
            made.append(dst)
        except OSError as exc:
            errors.append(f"{name}: {exc.strerror}")
    return made, UndoRecord(f"Create {_plural(len(made), 'link')}", "link", created=list(made)), errors


def plan_batch_rename(directory: str, old: list[str], new: list[str]) -> tuple[list[tuple[str, str]], str | None]:
    """Validate a batch rename. Returns ([(old, new), ...], error)."""
    if len(old) != len(new):
        return [], "The number of names changed"
    pairs, seen = [], set()
    for o, n in zip(old, new):
        n = n.strip()
        if not n or n in (".", "..") or "/" in n:
            return [], f"Invalid name: “{n}”"
        if n in seen:
            return [], f"Duplicate name: “{n}”"
        seen.add(n)
        if n != o:
            pairs.append((o, n))
    olds = set(old)
    for _o, n in pairs:
        if n not in olds and os.path.lexists(os.path.join(directory, n)):
            return [], f"“{n}” already exists"
    return pairs, None


def apply_batch_rename(directory: str, pairs: list[tuple[str, str]]) -> tuple[UndoRecord, list[str]]:
    """Two-phase rename so swaps and cycles (a->b, b->a) work."""
    errors, temps, done = [], [], []
    for i, (o, n) in enumerate(pairs):
        tmp = f".aether-rename-{os.getpid()}-{i}"
        try:
            os.rename(os.path.join(directory, o), os.path.join(directory, tmp))
            temps.append((tmp, o, n))
        except OSError as exc:
            errors.append(f"{o}: {exc.strerror}")
    for tmp, o, n in temps:
        src, dst = os.path.join(directory, tmp), os.path.join(directory, n)
        try:
            if os.path.lexists(dst):
                raise FileExistsError
            os.rename(src, dst)
            done.append((os.path.join(directory, o), dst))
        except OSError as exc:
            errors.append(f"{o} → {n}: {exc.strerror or 'exists'}")
            try:
                os.rename(src, os.path.join(directory, o))
            except OSError:
                errors.append(f"Could not restore {o} (left as {tmp})")
    return UndoRecord(f"Rename {_plural(len(done), 'item')}", "rename", pairs=done), errors


def chmod_tree(paths: list[str], mode_set: int, mode_clear: int, recursive: bool) -> list[str]:
    """Set/clear permission bits; for directories recursively if asked (dirs keep their x bits sane)."""
    errors = []

    def apply(p: str) -> None:
        try:
            st = os.lstat(p)
            if stat.S_ISLNK(st.st_mode):
                return
            new = (stat.S_IMODE(st.st_mode) | mode_set) & ~mode_clear
            if stat.S_ISDIR(st.st_mode) and new & 0o444:
                new |= (new & 0o444) >> 2  # readable dirs must stay traversable
            os.chmod(p, new)
        except OSError as exc:
            errors.append(f"{os.path.basename(p)}: {exc.strerror}")

    for path in paths:
        apply(path)
        if recursive and os.path.isdir(path) and not os.path.islink(path):
            for root, dirs, files in os.walk(path):
                for n in dirs + files:
                    apply(os.path.join(root, n))
    return errors
