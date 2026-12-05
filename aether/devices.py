"""Drives, partitions and removable media.

Enumeration uses ``lsblk --json``; mounting, unlocking and ejecting go through
UDisks2 (``udisksctl``), exactly like Dolphin, Nautilus and Thunar do, so it works
without root and respects polkit rules. Any filesystem the kernel (or an installed
FUSE helper) can read is supported: ext4, btrfs, xfs, f2fs, NTFS, exFAT, FAT,
HFS+, ISO9660/UDF, LUKS and BitLocker containers, ...
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import threading
from collections.abc import Callable
from dataclasses import dataclass, field

log = logging.getLogger(__name__)

LSBLK_COLUMNS = ("NAME,PATH,LABEL,PARTLABEL,FSTYPE,SIZE,MOUNTPOINTS,RM,HOTPLUG,TRAN,TYPE,MODEL,"
                 "UUID,PKNAME,RO,PARTTYPE")

# partitions that exist for the OS itself and are never interesting to browse
SYSTEM_MOUNTS = {"/", "/boot", "/boot/efi", "/efi", "/home", "/var", "/usr", "/nix", "/tmp", "/opt",
                 "/srv", "/var/log", "/var/cache", "/.snapshots", "/root", "[SWAP]"}
HIDDEN_PARTTYPES = {
    "c12a7328-f81f-11d2-ba4b-00a0c93ec93b",  # EFI system partition
    "de94bba4-06d1-4d40-a16a-bfd50179d6ac",  # Windows recovery
    "e3c9e316-0b5c-4db8-817d-f92df00215ae",  # Microsoft reserved
    "21686148-6449-6e6f-744e-656564454649",  # BIOS boot
    "0x27", "0xef",                          # MBR: hidden NTFS recovery, EFI
}
SKIP_FSTYPES = {"swap", "linux_raid_member", "LVM2_member", "zfs_member", "squashfs", "erofs"}
ENCRYPTED_FSTYPES = {"crypto_LUKS", "BitLocker"}
NETWORK_FSTYPES = {"cifs", "smb3", "nfs", "nfs4", "fuse.sshfs", "fuse.rclone", "davfs", "fuse.gvfsd-fuse"}

FS_NAMES = {
    "ntfs": "NTFS", "ntfs3": "NTFS", "vfat": "FAT", "exfat": "exFAT", "ext4": "ext4", "ext3": "ext3",
    "ext2": "ext2", "btrfs": "Btrfs", "xfs": "XFS", "f2fs": "F2FS", "hfsplus": "HFS+", "apfs": "APFS",
    "iso9660": "CD/DVD", "udf": "UDF", "crypto_LUKS": "Encrypted", "BitLocker": "BitLocker", "bcachefs": "bcachefs",
}
FS_PACKAGES = {  # Arch packages that provide userspace support
    "ntfs": "ntfs-3g", "exfat": "exfatprogs", "hfsplus": "hfsprogs", "apfs": "apfs-fuse-git (AUR)",
    "btrfs": "btrfs-progs", "xfs": "xfsprogs", "f2fs": "f2fs-tools", "BitLocker": "cryptsetup",
    "crypto_LUKS": "cryptsetup", "bcachefs": "bcachefs-tools",
}


class DeviceError(Exception):
    """A user-facing device error. ``can_retry_readonly`` suggests a read-only mount."""

    def __init__(self, message: str, can_retry_readonly: bool = False):
        super().__init__(message)
        self.can_retry_readonly = can_retry_readonly


def human_size(n: int) -> str:
    v = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if v < 1000 or unit == "PB":
            return f"{v:.0f} {unit}" if unit == "B" or v >= 100 else f"{v:.1f} {unit}"
        v /= 1000.0
    return f"{n} B"


@dataclass
class Device:
    path: str                    # /dev/sdb1 (for an unlocked container: the cleartext /dev/dm-N)
    name: str
    label: str
    fstype: str
    size: int
    mountpoints: list[str]
    removable: bool
    transport: str               # usb | nvme | sata | mmc | ...
    model: str
    uuid: str
    disk: str                    # parent whole-disk path, e.g. /dev/sdb (for eject)
    kind: str                    # usb | removable | internal | optical | network
    read_only: bool = False
    encrypted: bool = False      # sits inside a LUKS/BitLocker container
    locked: bool = False         # an encrypted container that is not unlocked yet
    container: str = ""          # backing encrypted partition (for locking again)
    children: list[str] = field(default_factory=list)

    @property
    def mountpoint(self) -> str | None:
        return self.mountpoints[0] if self.mountpoints else None

    @property
    def mounted(self) -> bool:
        return bool(self.mountpoints)

    @property
    def key(self) -> str:
        return self.uuid or self.path

    @property
    def display_name(self) -> str:
        if self.label:
            return self.label
        if self.kind == "network":
            return self.model or self.path
        fs = FS_NAMES.get(self.fstype, self.fstype or "Unknown")
        what = {"usb": "USB Drive", "removable": "Removable Drive", "optical": "Optical Disc"}.get(
            self.kind, "Volume")
        return f"{human_size(self.size)} {fs} {what}" if self.size else f"{fs} {what}"

    @property
    def description(self) -> str:
        bits = [FS_NAMES.get(self.fstype, self.fstype) or "no filesystem"]
        if self.size:
            bits.append(human_size(self.size))
        if self.model:
            bits.append(self.model)
        bits.append(self.path)
        if self.mountpoint:
            bits.append(f"mounted at {self.mountpoint}")
        return " · ".join(b for b in bits if b)

    @property
    def icon_name(self) -> str:
        if self.kind == "network":
            return "folder-remote"
        if self.kind == "optical":
            return "media-optical"
        if self.locked or self.encrypted:
            return "drive-harddisk-encrypted" if self.kind == "internal" else "drive-removable-media-encrypted"
        if self.kind in ("usb", "removable"):
            return "drive-removable-media-usb" if self.transport == "usb" else "drive-removable-media"
        return "drive-harddisk"

    @property
    def ejectable(self) -> bool:
        return self.kind in ("usb", "removable", "optical")


# =========================================================================== enumeration


def _run(argv: list[str], timeout: float = 30, input_text: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, input=input_text,
                          stdin=None if input_text is not None else subprocess.DEVNULL,
                          env=dict(os.environ, LC_ALL="C"))


def _lsblk() -> dict:
    if not shutil.which("lsblk"):
        raise DeviceError("lsblk not found (install util-linux)")
    proc = _run(["lsblk", "--json", "--bytes", "-o", LSBLK_COLUMNS])
    if proc.returncode != 0 and "MOUNTPOINTS" in proc.stderr:  # util-linux < 2.37
        proc = _run(["lsblk", "--json", "--bytes", "-o", LSBLK_COLUMNS.replace("MOUNTPOINTS", "MOUNTPOINT")])
    if proc.returncode != 0:
        raise DeviceError(proc.stderr.strip() or "lsblk failed")
    return json.loads(proc.stdout)


def _bool(v) -> bool:
    return v in (True, 1, "1", "true")


def _mounts(node: dict) -> list[str]:
    mps = node.get("mountpoints")
    if mps is None:
        mps = [node.get("mountpoint")]
    return [m for m in mps if m]


def parse_lsblk(data: dict, show_internal: bool = True) -> list[Device]:
    """Turn lsblk JSON into browsable devices (pure function, unit-tested)."""
    out: list[Device] = []

    def walk(node: dict, disk: dict, container: dict | None) -> None:
        ntype = node.get("type", "")
        fstype = node.get("fstype") or ""
        children = node.get("children") or []
        if ntype in ("loop", "zram") or (ntype == "rom" and not fstype):
            return
        if fstype in ENCRYPTED_FSTYPES:
            opened = [c for c in children if c.get("type") == "crypt"]
            if opened:
                for c in opened:
                    walk(c, disk, node)
            else:
                out.append(_make(node, disk, locked=True))
            return
        if children:
            for c in children:
                walk(c, disk, container)
            if ntype in ("disk", "rom"):
                if fstype and fstype not in SKIP_FSTYPES:  # partition-less disk (e.g. a "superfloppy" USB)
                    out.append(_make(node, disk, container=container))
            return
        if not fstype or fstype in SKIP_FSTYPES:
            return
        if (node.get("parttype") or "").lower() in HIDDEN_PARTTYPES and not _removable(disk):
            return
        mps = _mounts(node)
        if any(m in SYSTEM_MOUNTS for m in mps):
            return
        out.append(_make(node, disk, container=container))

    for disk in data.get("blockdevices", []):
        walk(disk, disk, None)
    if not show_internal:
        out = [d for d in out if d.kind != "internal"]
    order = {"usb": 0, "removable": 1, "optical": 2, "internal": 3}
    out.sort(key=lambda d: (order.get(d.kind, 9), d.disk, d.path))
    return out


def _removable(disk: dict) -> bool:
    return _bool(disk.get("rm")) or _bool(disk.get("hotplug")) or (disk.get("tran") or "") in ("usb", "mmc")


def _make(node: dict, disk: dict, container: dict | None = None, locked: bool = False) -> Device:
    tran = disk.get("tran") or ""
    if disk.get("type") == "rom" or node.get("type") == "rom":
        kind = "optical"
    elif tran == "usb":
        kind = "usb"
    elif _removable(disk):
        kind = "removable"
    else:
        kind = "internal"
    label = node.get("label") or node.get("partlabel") or ""
    if container is not None and not label:
        label = container.get("label") or container.get("partlabel") or ""
    if label in ("Basic data partition", "Microsoft basic data", "Linux filesystem"):
        label = ""  # generic GPT names are noise
    return Device(
        path=node.get("path") or f"/dev/{node.get('name')}", name=node.get("name", ""), label=label,
        fstype=node.get("fstype") or "", size=int(node.get("size") or 0), mountpoints=_mounts(node),
        removable=_removable(disk), transport=tran, model=(disk.get("model") or "").strip(),
        uuid=node.get("uuid") or "", disk=disk.get("path") or f"/dev/{disk.get('name')}", kind=kind,
        read_only=_bool(node.get("ro")), encrypted=container is not None or locked, locked=locked,
        container=(container.get("path") if container else (node.get("path") if locked else "")) or "",
    )


def network_mounts(mounts_file: str = "/proc/self/mounts") -> list[Device]:
    out = []
    try:
        with open(mounts_file, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) < 3 or parts[2] not in NETWORK_FSTYPES:
                    continue
                src = parts[0]
                mp = parts[1].replace("\\040", " ")
                out.append(Device(path=src, name=src, label=os.path.basename(mp) or src, fstype=parts[2], size=0,
                                  mountpoints=[mp], removable=False, transport="network", model=src, uuid=mp,
                                  disk="", kind="network"))
    except OSError:
        pass
    return out


def list_devices(show_internal: bool = True) -> list[Device]:
    return parse_lsblk(_lsblk(), show_internal) + network_mounts()


# =========================================================================== udisks actions


def _udisks() -> None:
    if not shutil.which("udisksctl"):
        raise DeviceError("udisksctl not found. Install UDisks2:  sudo pacman -S udisks2")


def _friendly(stderr: str, dev: Device | None) -> DeviceError:
    msg = stderr.strip().splitlines()[-1] if stderr.strip() else "unknown error"
    low = stderr.lower()
    fs = dev.fstype if dev else ""
    if "notauthorized" in low or "not authorized" in low:
        return DeviceError("Permission denied by polkit. Make sure a polkit authentication agent is running "
                           "(e.g. polkit-kde-agent, hyprpolkitagent, lxqt-policykit or polkit-gnome).")
    if "hibernat" in low or "unclean" in low or "fast startup" in low or "fast restart" in low:
        return DeviceError("Windows did not shut down cleanly (hibernation or Fast Startup is on), so the drive "
                           "is locked for writing. Shut Windows down fully (or disable Fast Startup), or open "
                           "it read-only.", can_retry_readonly=True)
    if "unknown filesystem type" in low or "wrong fs type" in low or "not supported" in low:
        pkg = FS_PACKAGES.get(fs)
        hint = f" Install support with:  sudo pacman -S {pkg}" if pkg and "AUR" not in pkg else (
            f" Install {pkg}." if pkg else "")
        return DeviceError(f"No driver for the {FS_NAMES.get(fs, fs) or 'unknown'} filesystem.{hint}")
    if "target is busy" in low or "device is busy" in low:
        return DeviceError("The drive is busy: close any files, terminals or programs using it and try again.")
    if "bad key" in low or "wrong passphrase" in low or "no key available" in low or "failed to activate" in low:
        return DeviceError("Wrong passphrase.")
    if "dirty" in low or "corrupt" in low or "fsck" in low:
        return DeviceError(f"The filesystem has errors ({msg}). Try opening it read-only, or repair it.",
                           can_retry_readonly=True)
    msg = re.sub(r"^Error \w+ [^:]+: ", "", msg)
    msg = re.sub(r"GDBus\.Error:[\w.]+: ", "", msg)
    return DeviceError(msg)


def mount(dev: Device, read_only: bool = False) -> str:
    """Mount *dev* and return its mount point."""
    if dev.mounted:
        return dev.mountpoint or ""
    if dev.locked:
        raise DeviceError("The drive is encrypted; unlock it first.")
    _udisks()
    argv = ["udisksctl", "mount", "-b", dev.path]
    if read_only:
        argv += ["-o", "ro"]
    proc = _run(argv, timeout=120)
    out = proc.stdout + proc.stderr
    if proc.returncode != 0:
        if "already mounted" in out.lower():
            m = re.search(r"already mounted at [`']?(.+?)[`']?\.?$", out.strip(), re.M)
            return m.group(1) if m else ""
        raise _friendly(proc.stderr or proc.stdout, dev)
    m = re.search(r"Mounted \S+ at (.+?)\.?$", proc.stdout.strip(), re.M)
    if not m:
        raise DeviceError(f"unexpected udisksctl output: {proc.stdout.strip()}")
    return m.group(1)


def unmount(dev: Device) -> None:
    if not dev.mounted:
        return
    if dev.kind == "network":
        for tool in (["fusermount3", "-u"], ["fusermount", "-u"], ["umount"]):
            if shutil.which(tool[0]):
                proc = _run([*tool, dev.mountpoint or ""])
                if proc.returncode == 0:
                    return
                raise _friendly(proc.stderr, dev)
        raise DeviceError("no unmount tool available")
    _udisks()
    proc = _run(["udisksctl", "unmount", "-b", dev.path], timeout=120)
    if proc.returncode != 0 and "not mounted" not in proc.stderr.lower():
        raise _friendly(proc.stderr, dev)


def unlock(dev: Device, passphrase: str) -> str:
    """Unlock a LUKS/BitLocker container. Returns the cleartext device path."""
    _udisks()
    proc = _run(["udisksctl", "unlock", "-b", dev.container or dev.path, "--key-file", "/dev/stdin"],
                timeout=120, input_text=passphrase)
    if proc.returncode != 0:
        raise _friendly(proc.stderr or proc.stdout, dev)
    m = re.search(r"Unlocked \S+ as (\S+?)\.?$", proc.stdout.strip(), re.M)
    if not m:
        raise DeviceError(f"unexpected udisksctl output: {proc.stdout.strip()}")
    return m.group(1)


def lock(dev: Device) -> None:
    if not dev.container:
        return
    _udisks()
    proc = _run(["udisksctl", "lock", "-b", dev.container])
    if proc.returncode != 0 and "not unlocked" not in proc.stderr.lower():
        raise _friendly(proc.stderr, dev)


def eject(dev: Device, all_devices: list[Device]) -> None:
    """Safely remove: unmount every volume on the same disk, lock containers, power the disk off."""
    if not dev.disk:
        unmount(dev)
        return
    for other in all_devices:
        if other.disk == dev.disk:
            unmount(other)
            if other.encrypted and not other.locked:
                lock(other)
    _udisks()
    proc = _run(["udisksctl", "power-off", "-b", dev.disk], timeout=60)
    if proc.returncode != 0:
        # optical drives and some card readers cannot be powered off; unmounting is enough
        if dev.kind == "optical" and shutil.which("eject"):
            _run(["eject", dev.disk])
            return
        if "not supported" in proc.stderr.lower() or "no usb" in proc.stderr.lower():
            return
        raise _friendly(proc.stderr, dev)


def mount_by_path(path: str, devices: list[Device]) -> Device | None:
    for d in devices:
        if d.path == path:
            return d
    return None


# =========================================================================== hotplug monitor


class DeviceMonitor:
    """Polls lsblk in a background thread and reports changes (cheap: one exec per interval)."""

    def __init__(self, callback: Callable[[list[Device], list[Device]], None], interval: float = 2.0,
                 show_internal: bool = True):
        self.callback = callback        # (devices, newly_added)
        self.interval = interval
        self.show_internal = show_internal
        self.devices: list[Device] = []
        self._stop = threading.Event()
        self._kick = threading.Event()
        self._thread: threading.Thread | None = None
        self.error = ""

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="aether-devices", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._kick.set()

    def refresh(self) -> None:
        self._kick.set()

    def _signature(self, devs: list[Device]) -> list[tuple]:
        return [(d.path, d.label, d.fstype, tuple(d.mountpoints), d.locked, d.size) for d in devs]

    def _loop(self) -> None:
        first = True
        while not self._stop.is_set():
            try:
                devs = list_devices(self.show_internal)
                self.error = ""
            except (DeviceError, OSError, ValueError, subprocess.SubprocessError) as exc:
                self.error = str(exc)
                devs = self.devices
            if first or self._signature(devs) != self._signature(self.devices):
                old = {d.path for d in self.devices}
                added = [] if first else [d for d in devs if d.path not in old]
                self.devices = devs
                try:
                    self.callback(devs, added)
                except Exception:  # noqa: BLE001
                    log.exception("device callback failed")
                first = False
            self._kick.wait(self.interval)
            self._kick.clear()
