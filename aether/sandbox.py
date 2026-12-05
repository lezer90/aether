"""Ephemeral Bubblewrap (bwrap) / overlayfs "Detonate" sandbox launcher."""

from __future__ import annotations

import logging
import os
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass

log = logging.getLogger(__name__)

SCRIPT_EXTS = {".sh", ".bash", ".zsh", ".fish", ".py", ".js", ".mjs", ".rb", ".pl", ".lua"}
APPIMAGE_EXTS = (".appimage",)


class SandboxError(Exception):
    pass


@dataclass
class SandboxRun:
    argv: list[str]
    workdir: str
    cleanup: Callable[[], None]


def bwrap_available() -> bool:
    return bool(shutil.which("bwrap"))


def _bwrap_supports_tmp_overlay() -> bool:
    if not bwrap_available():
        return False
    try:
        out = subprocess.run(["bwrap", "--help"], capture_output=True, text=True, timeout=2.0)
        return "--tmp-overlay" in out.stdout
    except (OSError, subprocess.SubprocessError):
        return False


def is_detonatable(path: str) -> bool:
    if not path or os.path.isdir(path):
        return False
    low = path.lower()
    if low.endswith(APPIMAGE_EXTS) or os.path.splitext(low)[1] in SCRIPT_EXTS:
        return True
    try:
        st = os.stat(path)
        return bool(st.st_mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH))
    except OSError:
        return False


def _interpreter_for(path: str) -> list[str]:
    low = path.lower()
    ext = os.path.splitext(low)[1]
    if ext in (".sh", ".bash"):
        return ["/bin/bash" if shutil.which("bash") else "/bin/sh", path]
    if ext == ".py":
        return ["python3", path]
    if ext in (".js", ".mjs"):
        return ["node", path] if shutil.which("node") else [path]
    if ext == ".rb":
        return ["ruby", path] if shutil.which("ruby") else [path]
    return [path]


def build_bwrap_command(
    target_path: str,
    allow_network: bool = False,
    allow_gui: bool = True,
    use_tmp_overlay: bool | None = None,
) -> SandboxRun:
    """Build an isolated ephemeral bwrap command for *target_path*."""
    bwrap = shutil.which("bwrap")
    if not bwrap:
        raise SandboxError("Bubblewrap (bwrap) is not installed.")
    abs_target = os.path.abspath(target_path)
    if not os.path.isfile(abs_target):
        raise SandboxError(f"Target file does not exist: {abs_target}")

    parent = os.path.dirname(abs_target)
    name = os.path.basename(abs_target)
    ephemeral_dir = tempfile.mkdtemp(prefix="aether-detonate-")

    def cleanup() -> None:
        shutil.rmtree(ephemeral_dir, ignore_errors=True)

    overlay_ok = _bwrap_supports_tmp_overlay() if use_tmp_overlay is None else use_tmp_overlay
    sandbox_target = f"/sandbox/{name}"

    cmd: list[str] = [
        bwrap,
        "--die-with-parent",
        "--new-session",
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
    ]
    if not allow_network:
        cmd.append("--unshare-net")

    for sysdir in ("/usr", "/lib", "/lib64", "/bin", "/sbin"):
        if os.path.exists(sysdir):
            cmd.extend(["--ro-bind", sysdir, sysdir])
    for ro_opt in ("/etc", "/opt"):
        if os.path.exists(ro_opt):
            cmd.extend(["--ro-bind-try", ro_opt, ro_opt])

    cmd.extend([
        "--dev", "/dev",
        "--proc", "/proc",
        "--tmpfs", "/tmp",
        "--tmpfs", "/run",
        "--tmpfs", "/home/sandbox",
        "--setenv", "HOME", "/home/sandbox",
        "--setenv", "XDG_CONFIG_HOME", "/home/sandbox/.config",
        "--setenv", "XDG_DATA_HOME", "/home/sandbox/.local/share",
        "--setenv", "XDG_CACHE_HOME", "/home/sandbox/.cache",
        "--setenv", "APPIMAGE_EXTRACT_AND_RUN", "1",
    ])

    # Optional Wayland / X11 display pass-through when launching GUI apps/AppImages
    if allow_gui:
        runtime = os.environ.get("XDG_RUNTIME_DIR")
        wayland_disp = os.environ.get("WAYLAND_DISPLAY")
        if runtime and wayland_disp:
            sock = os.path.join(runtime, wayland_disp)
            if os.path.exists(sock):
                cmd.extend(["--dir", "/run/sandbox-xdg",
                            "--ro-bind-try", sock, f"/run/sandbox-xdg/{wayland_disp}",
                            "--setenv", "XDG_RUNTIME_DIR", "/run/sandbox-xdg",
                            "--setenv", "WAYLAND_DISPLAY", wayland_disp])
        disp = os.environ.get("DISPLAY")
        if disp and os.path.exists("/tmp/.X11-unix"):
            cmd.extend(["--ro-bind-try", "/tmp/.X11-unix", "/tmp/.X11-unix",
                        "--setenv", "DISPLAY", disp])

    if overlay_ok:
        cmd.extend(["--overlay-src", parent, "--tmp-overlay", "/sandbox"])
    else:
        copied = os.path.join(ephemeral_dir, name)
        shutil.copy2(abs_target, copied)
        os.chmod(copied, os.stat(abs_target).st_mode | stat.S_IXUSR)
        cmd.extend(["--bind", ephemeral_dir, "/sandbox"])

    cmd.extend(["--chdir", "/sandbox", "--"])
    inner_cmd = _interpreter_for(sandbox_target)
    if inner_cmd[0] == sandbox_target and not os.access(abs_target, os.X_OK):
        # Ensure scripts or binaries without +x can still be detonated via tmp copy or sh
        inner_cmd = ["/bin/sh", sandbox_target]
    cmd.extend(inner_cmd)
    return SandboxRun(argv=cmd, workdir=ephemeral_dir, cleanup=cleanup)


def spawn_detonate(
    target_path: str,
    allow_network: bool = False,
    allow_gui: bool = True,
) -> tuple[subprocess.Popen, SandboxRun]:
    """Launch *target_path* in an ephemeral sandbox. Caller should reap & call ``run.cleanup()``."""
    run = build_bwrap_command(target_path, allow_network=allow_network, allow_gui=allow_gui)
    try:
        proc = subprocess.Popen(
            run.argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        )
    except OSError as exc:
        run.cleanup()
        raise SandboxError(f"Failed to launch sandbox: {exc}") from exc
    return proc, run
