"""FreeDesktop.org Trash specification (v1.0) implementation.

Files are moved (never copied) into the trash, so trashing is atomic and fast.
Items on other filesystems go to $topdir/.Trash/$uid or $topdir/.Trash-$uid,
exactly as file managers like Thunar, Nautilus and Dolphin expect.
"""

from __future__ import annotations

import errno
import os
import stat
import time
from dataclasses import dataclass
from urllib.parse import quote_from_bytes, unquote_to_bytes


def xdg_data_home() -> str:
    return os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")


class TrashError(Exception):
    pass


@dataclass
class TrashRecord:
    original: str
    trashed: str
    info: str


def home_trash() -> str:
    return os.path.join(xdg_data_home(), "Trash")


def _ensure(path: str) -> None:
    os.makedirs(path, mode=0o700, exist_ok=True)


def _mount_point(path: str) -> str:
    path = os.path.realpath(path)
    while not os.path.ismount(path):
        parent = os.path.dirname(path)
        if parent == path:
            break
        path = parent
    return path


def _trash_for(path: str) -> tuple[str, str | None]:
    """Return (trash_dir, topdir_or_None). topdir is set for non-home trashes."""
    home = home_trash()
    _ensure(os.path.join(home, "files"))
    _ensure(os.path.join(home, "info"))
    parent = os.path.dirname(os.path.abspath(path))
    if os.stat(parent).st_dev == os.stat(home).st_dev:
        return home, None
    top = _mount_point(parent)
    uid = os.getuid()
    shared = os.path.join(top, ".Trash")
    try:
        st = os.lstat(shared)
        if stat.S_ISDIR(st.st_mode) and (st.st_mode & stat.S_ISVTX) and not stat.S_ISLNK(st.st_mode):
            cand = os.path.join(shared, str(uid))
            _ensure(os.path.join(cand, "files"))
            _ensure(os.path.join(cand, "info"))
            return cand, top
    except OSError:
        pass
    cand = os.path.join(top, f".Trash-{uid}")
    try:
        _ensure(os.path.join(cand, "files"))
        _ensure(os.path.join(cand, "info"))
    except OSError as exc:
        raise TrashError(f"no usable trash on {top}: {exc.strerror}") from exc
    return cand, top


def put(path: str) -> TrashRecord:
    path = os.path.abspath(path)
    if not os.path.lexists(path):
        raise TrashError(f"{path}: no such file")
    trash, top = _trash_for(path)
    files, info = os.path.join(trash, "files"), os.path.join(trash, "info")
    base = os.path.basename(path.rstrip(os.sep)) or "root"
    stored = path if top is None else os.path.relpath(path, top)
    body = (
        "[Trash Info]\n"
        f"Path={quote_from_bytes(os.fsencode(stored), safe=b'/')}\n"
        f"DeletionDate={time.strftime('%Y-%m-%dT%H:%M:%S')}\n"
    ).encode()
    stem, ext = os.path.splitext(base)
    n = 1
    while True:
        name = base if n == 1 else f"{stem}.{n}{ext}"
        info_path = os.path.join(info, name + ".trashinfo")
        try:
            fd = os.open(info_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            n += 1
            continue
        if os.path.lexists(os.path.join(files, name)):  # orphan in files/, skip it
            os.close(fd)
            os.unlink(info_path)
            n += 1
            continue
        break
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(body)
        target = os.path.join(files, name)
        os.rename(path, target)
    except OSError as exc:
        try:
            os.unlink(info_path)
        except OSError:
            pass
        if exc.errno == errno.EXDEV:
            raise TrashError("cannot trash across filesystems") from exc
        raise TrashError(f"{base}: {exc.strerror}") from exc
    return TrashRecord(path, target, info_path)


def restore(rec: TrashRecord) -> None:
    if os.path.lexists(rec.original):
        raise TrashError(f"{rec.original} already exists")
    os.makedirs(os.path.dirname(rec.original), exist_ok=True)
    os.rename(rec.trashed, rec.original)
    try:
        os.unlink(rec.info)
    except OSError:
        pass


def read_info(info_path: str) -> str | None:
    try:
        with open(info_path, "rb") as fh:
            for line in fh.read().splitlines():
                if line.startswith(b"Path="):
                    return os.fsdecode(unquote_to_bytes(line[5:]))
    except OSError:
        return None
    return None


# =========================================================================== browsing the trash


@dataclass
class TrashItem:
    name: str            # name inside files/
    trashed: str         # absolute path inside files/
    info: str            # .trashinfo path
    original: str        # where it came from
    deleted: str         # ISO date string as stored
    trash_dir: str

    @property
    def record(self) -> TrashRecord:
        return TrashRecord(self.original, self.trashed, self.info)


def _parse_info(info_path: str) -> tuple[str | None, str]:
    path, date = None, ""
    try:
        with open(info_path, "rb") as fh:
            for line in fh.read().splitlines():
                if line.startswith(b"Path="):
                    path = os.fsdecode(unquote_to_bytes(line[5:].strip()))
                elif line.startswith(b"DeletionDate="):
                    date = line[13:].strip().decode(errors="replace")
    except OSError:
        return None, ""
    return path, date


def trash_dirs() -> list[str]:
    """The home trash plus per-volume trash directories of mounted filesystems."""
    dirs = [home_trash()]
    uid = os.getuid()
    try:
        with open("/proc/self/mounts", encoding="utf-8", errors="replace") as fh:
            mounts = [ln.split()[1].replace("\\040", " ") for ln in fh if len(ln.split()) > 1]
    except OSError:
        mounts = []
    for top in mounts:
        if top.startswith(("/proc", "/sys", "/dev", "/run/user")) or top == "/":
            continue
        for cand in (os.path.join(top, ".Trash", str(uid)), os.path.join(top, f".Trash-{uid}")):
            if os.path.isdir(os.path.join(cand, "files")) and cand not in dirs:
                dirs.append(cand)
    return dirs


def list_items() -> list[TrashItem]:
    items: list[TrashItem] = []
    for tdir in trash_dirs():
        files, info = os.path.join(tdir, "files"), os.path.join(tdir, "info")
        top = None if tdir == home_trash() else (tdir.rstrip("/").rsplit("/.Trash", 1)[0] or "/")
        try:
            names = os.listdir(files)
        except OSError:
            continue
        for name in names:
            ipath = os.path.join(info, name + ".trashinfo")
            orig, date = _parse_info(ipath)
            if orig is None:
                orig = name
            elif top and not os.path.isabs(orig):
                orig = os.path.join(top, orig)
            items.append(TrashItem(name, os.path.join(files, name), ipath, orig, date, tdir))
    items.sort(key=lambda i: i.deleted, reverse=True)
    return items


def count() -> int:
    total = 0
    for tdir in trash_dirs():
        try:
            total += len(os.listdir(os.path.join(tdir, "files")))
        except OSError:
            pass
    return total


def restore_item(item: TrashItem, destination: str | None = None) -> str:
    target = destination or item.original
    if os.path.lexists(target):
        raise TrashError(f"“{os.path.basename(target)}” already exists in {os.path.dirname(target)}")
    restore(TrashRecord(target, item.trashed, item.info))
    return target


def delete_item(item: TrashItem) -> None:
    import shutil
    if os.path.isdir(item.trashed) and not os.path.islink(item.trashed):
        shutil.rmtree(item.trashed)
    elif os.path.lexists(item.trashed):
        os.unlink(item.trashed)
    try:
        os.unlink(item.info)
    except OSError:
        pass


def empty(cancel=None) -> list[str]:
    errors = []
    for item in list_items():
        if cancel is not None and cancel.is_set():
            break
        try:
            delete_item(item)
        except OSError as exc:
            errors.append(f"{item.name}: {exc.strerror}")
    return errors
