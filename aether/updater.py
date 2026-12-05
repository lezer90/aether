"""In-app updates from GitHub Releases.

How Aether was installed decides how it updates:

* ``managed`` - installed by ``scripts/install.sh`` into ``~/.local/share/aether``.
  The release tarball is downloaded, verified against the release's ``SHA256SUMS``,
  unpacked into ``versions/<version>/`` and the ``current`` symlink is switched
  atomically. The previous version is kept, so ``rollback()`` is instant.
* ``git``     - running from a git clone: ``git pull --ff-only`` (refuses if you have local changes).
* ``package`` - installed by pacman/AUR: the app only tells you a new version exists.

Only the standard library is used. Set ``GITHUB_REPO`` in ``aether/__init__.py``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass

from aether import GITHUB_REPO, __version__

log = logging.getLogger(__name__)

API = "https://api.github.com/repos/{repo}/releases/latest"
USER_AGENT = f"Aether/{__version__} (+https://github.com/{GITHUB_REPO})"
APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INSTALL_HOME = os.path.join(os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"), "aether")


class UpdateError(Exception):
    pass


@dataclass
class Release:
    version: str
    tag: str
    name: str
    notes: str
    url: str                    # release page
    tarball_url: str | None     # aether-<version>.tar.gz asset
    checksums_url: str | None   # SHA256SUMS asset
    published: str


def parse_version(v: str) -> tuple:
    """'v2.1.0' -> (2, 1, 0, 1); pre-releases ('2.1.0-rc1') sort before the final release."""
    v = v.strip().lstrip("vV")
    m = re.match(r"^(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:[-.+]?(.*))?$", v)
    if not m:
        return (0, 0, 0, 0)
    major, minor, patch, rest = int(m.group(1)), int(m.group(2) or 0), int(m.group(3) or 0), m.group(4) or ""
    final = 0 if rest and not rest.startswith(("post",)) else 1
    return (major, minor, patch, final, rest)


def is_newer(remote: str, local: str = __version__) -> bool:
    return parse_version(remote) > parse_version(local)


def repo_configured() -> bool:
    return bool(GITHUB_REPO) and "your-github-username" not in GITHUB_REPO.lower()


def _get(url: str, timeout: float = 15.0, accept: str = "application/vnd.github+json") -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": accept})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise UpdateError("No published release found on GitHub yet.") from exc
        if exc.code == 403:
            raise UpdateError("GitHub rate limit reached; try again later.") from exc
        raise UpdateError(f"GitHub returned HTTP {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise UpdateError(f"Cannot reach GitHub ({getattr(exc, 'reason', exc)})") from exc


def check_latest(timeout: float = 15.0) -> Release:
    if not repo_configured():
        raise UpdateError("Updates are not configured: set GITHUB_REPO in aether/__init__.py")
    data = json.loads(_get(API.format(repo=GITHUB_REPO), timeout))
    tag = data.get("tag_name", "")
    version = tag.lstrip("vV")
    tarball = checksums = None
    for asset in data.get("assets", []):
        name = asset.get("name", "")
        if name == f"aether-{version}.tar.gz":
            tarball = asset.get("browser_download_url")
        elif name == "SHA256SUMS":
            checksums = asset.get("browser_download_url")
    return Release(version=version, tag=tag, name=data.get("name") or tag, notes=data.get("body") or "",
                   url=data.get("html_url", ""), tarball_url=tarball, checksums_url=checksums,
                   published=(data.get("published_at") or "")[:10])


# =========================================================================== install detection


def install_type(root: str = APP_ROOT) -> str:
    marker = os.path.join(root, ".aether-install")
    if os.path.exists(marker):
        try:
            with open(marker, encoding="utf-8") as fh:
                return fh.read().strip() or "managed"
        except OSError:
            return "managed"
    if os.path.isdir(os.path.join(root, ".git")):
        return "git"
    if root.startswith(("/usr/", "/opt/")):
        return "package"
    return "unknown"


def describe_install(kind: str | None = None) -> str:
    kind = kind or install_type()
    return {
        "managed": "Installed with install.sh - updates are installed automatically.",
        "git": "Running from a git checkout - updates use git pull.",
        "package": "Installed by your package manager - update with pacman / your AUR helper.",
        "unknown": "Unknown install type - download the new release manually.",
    }[kind]


# =========================================================================== apply


def _verify(path: str, checksums: bytes, name: str) -> None:
    want = None
    for line in checksums.decode(errors="replace").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].lstrip("*") == name:
            want = parts[0].lower()
    if not want:
        raise UpdateError(f"{name} is not listed in SHA256SUMS")
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    if h.hexdigest() != want:
        raise UpdateError("Checksum mismatch - the download is corrupted or was tampered with. Nothing was changed.")


def _download(url: str, dest: str, progress: Callable[[int, int], None] | None) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/octet-stream"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp, open(dest, "wb") as out:
            total = int(resp.headers.get("Content-Length") or 0)
            done = 0
            while True:
                buf = resp.read(1 << 16)
                if not buf:
                    break
                out.write(buf)
                done += len(buf)
                if progress:
                    progress(done, total)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise UpdateError(f"Download failed: {exc}") from exc


def _safe_extract(tar_path: str, dest: str) -> str:
    with tarfile.open(tar_path) as tf:
        root = os.path.realpath(dest)
        for m in tf.getmembers():
            target = os.path.realpath(os.path.join(dest, m.name))
            if not (target == root or target.startswith(root + os.sep)) or m.isdev():
                raise UpdateError(f"Unsafe path in update archive: {m.name}")
        try:
            tf.extractall(dest, filter="data")
        except TypeError:
            tf.extractall(dest)
    entries = os.listdir(dest)
    if len(entries) == 1 and os.path.isdir(os.path.join(dest, entries[0])):
        return os.path.join(dest, entries[0])
    return dest


def apply_managed(rel: Release, progress: Callable[[str, float], None] | None = None) -> str:
    """Download, verify and activate *rel*. Returns the new version directory."""
    if not rel.tarball_url or not rel.checksums_url:
        raise UpdateError("This release has no aether-<version>.tar.gz / SHA256SUMS assets.")
    versions = os.path.join(INSTALL_HOME, "versions")
    current = os.path.join(INSTALL_HOME, "current")
    os.makedirs(versions, exist_ok=True)
    target = os.path.join(versions, rel.version)
    report = progress or (lambda _s, _f: None)
    with tempfile.TemporaryDirectory(prefix="aether-update-", dir=INSTALL_HOME) as tmp:
        tar_path = os.path.join(tmp, f"aether-{rel.version}.tar.gz")
        report("Downloading…", 0.0)
        _download(rel.tarball_url, tar_path, lambda d, t: report("Downloading…", d / t if t else 0.0))
        report("Verifying…", 0.9)
        _verify(tar_path, _get(rel.checksums_url, accept="application/octet-stream"), os.path.basename(tar_path))
        unpack = os.path.join(tmp, "unpack")
        os.makedirs(unpack)
        src = _safe_extract(tar_path, unpack)
        if not os.path.exists(os.path.join(src, "aether", "__init__.py")):
            raise UpdateError("The update archive does not contain Aether")
        with open(os.path.join(src, ".aether-install"), "w", encoding="utf-8") as fh:
            fh.write("managed\n")
        if os.path.exists(target):
            shutil.rmtree(target)
        shutil.move(src, target)
    report("Installing dependencies…", 0.95)
    pip = os.path.join(INSTALL_HOME, "venv", "bin", "pip")
    req = os.path.join(target, "requirements.txt")
    if os.path.exists(pip) and os.path.exists(req):
        proc = subprocess.run([pip, "install", "--quiet", "-r", req], capture_output=True, text=True)
        if proc.returncode != 0:
            shutil.rmtree(target, ignore_errors=True)
            raise UpdateError("Installing dependencies failed; still on the old version.\n"
                              + (proc.stderr.strip().splitlines() or [""])[-1])
    # atomic switch of the 'current' symlink, remembering the previous version for rollback
    previous = os.path.realpath(current) if os.path.islink(current) else ""
    tmp_link = current + ".new"
    if os.path.lexists(tmp_link):
        os.unlink(tmp_link)
    os.symlink(os.path.relpath(target, INSTALL_HOME), tmp_link)
    os.replace(tmp_link, current)
    if previous and previous != target:
        with open(os.path.join(INSTALL_HOME, "previous"), "w", encoding="utf-8") as fh:
            fh.write(previous)
    _prune(versions, keep={os.path.realpath(target), previous})
    report("Done", 1.0)
    return target


def _prune(versions: str, keep: set[str]) -> None:
    for name in os.listdir(versions):
        path = os.path.realpath(os.path.join(versions, name))
        if path not in keep:
            shutil.rmtree(path, ignore_errors=True)


def rollback() -> str:
    prev_file = os.path.join(INSTALL_HOME, "previous")
    try:
        with open(prev_file, encoding="utf-8") as fh:
            previous = fh.read().strip()
    except OSError as exc:
        raise UpdateError("No previous version to roll back to") from exc
    if not os.path.isdir(previous):
        raise UpdateError("The previous version was removed")
    current = os.path.join(INSTALL_HOME, "current")
    tmp_link = current + ".new"
    if os.path.lexists(tmp_link):
        os.unlink(tmp_link)
    os.symlink(os.path.relpath(previous, INSTALL_HOME), tmp_link)
    os.replace(tmp_link, current)
    os.unlink(prev_file)
    return previous


def apply_git(root: str = APP_ROOT) -> str:
    git = shutil.which("git")
    if not git:
        raise UpdateError("git is not installed")
    status = subprocess.run([git, "-C", root, "status", "--porcelain", "--untracked-files=no"],
                            capture_output=True, text=True)
    if status.stdout.strip():
        raise UpdateError("You have local changes in the git checkout; commit or stash them first.")
    proc = subprocess.run([git, "-C", root, "pull", "--ff-only"], capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        raise UpdateError((proc.stderr or proc.stdout).strip() or "git pull failed")
    req = os.path.join(root, "requirements.txt")
    if os.path.exists(req) and sys.prefix != sys.base_prefix:  # inside a venv: keep deps in sync
        subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "-r", req], capture_output=True)
    return proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else "Already up to date."


def apply(rel: Release, progress: Callable[[str, float], None] | None = None) -> str:
    kind = install_type()
    if kind == "managed":
        apply_managed(rel, progress)
        return f"Aether {rel.version} installed. Restart to use it."
    if kind == "git":
        return apply_git() + " - restart Aether to use the new version."
    if kind == "package":
        raise UpdateError("Aether was installed by your package manager. Update it with: yay -Syu aether")
    raise UpdateError(f"Download it from {rel.url}")
