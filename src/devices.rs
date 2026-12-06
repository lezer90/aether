//! Drives, partitions and removable media.
//!
//! Enumeration uses `lsblk --json`; mounting, unlocking and ejecting go through
//! UDisks2 (`udisksctl`), exactly like Dolphin, Nautilus and Thunar do, so it works
//! without root and respects polkit rules.

use serde_json::Value;
use std::collections::HashSet;
use std::fmt;
use std::fs;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::process::{Command, Output, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::thread::{self, JoinHandle};
use std::time::Duration;

pub const LSBLK_COLUMNS: &str = "NAME,PATH,LABEL,PARTLABEL,FSTYPE,SIZE,MOUNTPOINTS,RM,HOTPLUG,TRAN,TYPE,MODEL,UUID,PKNAME,RO,PARTTYPE";

pub const SYSTEM_MOUNTS: &[&str] = &[
    "/",
    "/boot",
    "/boot/efi",
    "/efi",
    "/home",
    "/var",
    "/usr",
    "/nix",
    "/tmp",
    "/opt",
    "/srv",
    "/var/log",
    "/var/cache",
    "/.snapshots",
    "/root",
    "[SWAP]",
];

pub const HIDDEN_PARTTYPES: &[&str] = &[
    "c12a7328-f81f-11d2-ba4b-00a0c93ec93b",
    "de94bba4-06d1-4d40-a16a-bfd50179d6ac",
    "e3c9e316-0b5c-4db8-817d-f92df00215ae",
    "21686148-6449-6e6f-744e-656564454649",
    "0x27",
    "0xef",
];

pub const SKIP_FSTYPES: &[&str] = &[
    "swap",
    "linux_raid_member",
    "LVM2_member",
    "zfs_member",
    "squashfs",
    "erofs",
];
pub const ENCRYPTED_FSTYPES: &[&str] = &["crypto_LUKS", "BitLocker"];
pub const NETWORK_FSTYPES: &[&str] = &[
    "cifs",
    "smb3",
    "nfs",
    "nfs4",
    "fuse.sshfs",
    "fuse.rclone",
    "davfs",
    "fuse.gvfsd-fuse",
];

pub fn fs_display_name(fs: &str) -> &str {
    match fs {
        "ntfs" | "ntfs3" => "NTFS",
        "vfat" => "FAT",
        "exfat" => "exFAT",
        "ext4" => "ext4",
        "ext3" => "ext3",
        "ext2" => "ext2",
        "btrfs" => "Btrfs",
        "xfs" => "XFS",
        "f2fs" => "F2FS",
        "hfsplus" => "HFS+",
        "apfs" => "APFS",
        "iso9660" => "CD/DVD",
        "udf" => "UDF",
        "crypto_LUKS" => "Encrypted",
        "BitLocker" => "BitLocker",
        "bcachefs" => "bcachefs",
        other => other,
    }
}

pub fn fs_package(fs: &str) -> Option<&'static str> {
    match fs {
        "ntfs" => Some("ntfs-3g"),
        "exfat" => Some("exfatprogs"),
        "hfsplus" => Some("hfsprogs"),
        "apfs" => Some("apfs-fuse-git (AUR)"),
        "btrfs" => Some("btrfs-progs"),
        "xfs" => Some("xfsprogs"),
        "f2fs" => Some("f2fs-tools"),
        "BitLocker" | "crypto_LUKS" => Some("cryptsetup"),
        "bcachefs" => Some("bcachefs-tools"),
        _ => None,
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DeviceError {
    pub message: String,
    pub can_retry_readonly: bool,
}

impl DeviceError {
    pub fn new(message: impl Into<String>, can_retry_readonly: bool) -> Self {
        Self {
            message: message.into(),
            can_retry_readonly,
        }
    }
}

impl fmt::Display for DeviceError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.message)
    }
}

impl std::error::Error for DeviceError {}

pub fn human_size(n: u64) -> String {
    let mut v = n as f64;
    let units = ["B", "KB", "MB", "GB", "TB", "PB"];
    for unit in units {
        if v < 1000.0 || unit == "PB" {
            return if unit == "B" || v >= 100.0 {
                format!("{:.0} {}", v, unit)
            } else {
                format!("{:.1} {}", v, unit)
            };
        }
        v /= 1000.0;
    }
    format!("{} B", n)
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Device {
    pub path: String,
    pub name: String,
    pub label: String,
    pub fstype: String,
    pub size: u64,
    pub mountpoints: Vec<String>,
    pub removable: bool,
    pub transport: String,
    pub model: String,
    pub uuid: String,
    pub disk: String,
    /// `usb | removable | internal | optical | network`
    pub kind: String,
    pub read_only: bool,
    pub encrypted: bool,
    pub locked: bool,
    pub container: String,
    pub children: Vec<String>,
}

impl Device {
    pub fn mountpoint(&self) -> Option<&str> {
        self.mountpoints.first().map(String::as_str)
    }

    pub fn mounted(&self) -> bool {
        !self.mountpoints.is_empty()
    }

    pub fn key(&self) -> &str {
        if !self.uuid.is_empty() {
            &self.uuid
        } else {
            &self.path
        }
    }

    pub fn display_name(&self) -> String {
        if !self.label.is_empty() {
            return self.label.clone();
        }
        if self.kind == "network" {
            return if !self.model.is_empty() {
                self.model.clone()
            } else {
                self.path.clone()
            };
        }
        let fs = if self.fstype.is_empty() {
            "Unknown"
        } else {
            fs_display_name(&self.fstype)
        };
        let what = match self.kind.as_str() {
            "usb" => "USB Drive",
            "removable" => "Removable Drive",
            "optical" => "Optical Disc",
            _ => "Volume",
        };
        if self.size > 0 {
            format!("{} {} {}", human_size(self.size), fs, what)
        } else {
            format!("{} {}", fs, what)
        }
    }

    pub fn description(&self) -> String {
        let fs = if self.fstype.is_empty() {
            "no filesystem"
        } else {
            fs_display_name(&self.fstype)
        };
        let mut bits: Vec<String> = vec![fs.to_string()];
        if self.size > 0 {
            bits.push(human_size(self.size));
        }
        if !self.model.is_empty() {
            bits.push(self.model.clone());
        }
        bits.push(self.path.clone());
        if let Some(mp) = self.mountpoint() {
            bits.push(format!("mounted at {}", mp));
        }
        bits.into_iter()
            .filter(|b| !b.is_empty())
            .collect::<Vec<_>>()
            .join(" · ")
    }

    pub fn icon_name(&self) -> &'static str {
        if self.kind == "network" {
            return "folder-remote";
        }
        if self.kind == "optical" {
            return "media-optical";
        }
        if self.locked || self.encrypted {
            return if self.kind == "internal" {
                "drive-harddisk-encrypted"
            } else {
                "drive-removable-media-encrypted"
            };
        }
        if self.kind == "usb" || self.kind == "removable" {
            return if self.transport == "usb" {
                "drive-removable-media-usb"
            } else {
                "drive-removable-media"
            };
        }
        "drive-harddisk"
    }

    pub fn ejectable(&self) -> bool {
        matches!(self.kind.as_str(), "usb" | "removable" | "optical")
    }
}

fn which(bin: &str) -> Option<PathBuf> {
    let path_var = std::env::var_os("PATH")?;
    for dir in std::env::split_paths(&path_var) {
        let cand = dir.join(bin);
        if cand.is_file() {
            return Some(cand);
        }
    }
    None
}

fn run_cmd(argv: &[&str], input_text: Option<&str>) -> Result<Output, DeviceError> {
    let mut cmd = Command::new(argv[0]);
    cmd.args(&argv[1..]).env("LC_ALL", "C");
    if input_text.is_some() {
        cmd.stdin(Stdio::piped());
    } else {
        cmd.stdin(Stdio::null());
    }
    cmd.stdout(Stdio::piped()).stderr(Stdio::piped());

    let mut child = cmd
        .spawn()
        .map_err(|e| DeviceError::new(e.to_string(), false))?;
    if let Some(txt) = input_text {
        if let Some(mut stdin) = child.stdin.take() {
            let _ = stdin.write_all(txt.as_bytes());
        }
    }
    child
        .wait_with_output()
        .map_err(|e| DeviceError::new(e.to_string(), false))
}

fn lsblk() -> Result<Value, DeviceError> {
    if which("lsblk").is_none() {
        return Err(DeviceError::new("lsblk not found (install util-linux)", false));
    }
    let mut out = run_cmd(&["lsblk", "--json", "--bytes", "-o", LSBLK_COLUMNS], None)?;
    let stderr = String::from_utf8_lossy(&out.stderr);
    if !out.status.success() && stderr.contains("MOUNTPOINTS") {
        let cols = LSBLK_COLUMNS.replace("MOUNTPOINTS", "MOUNTPOINT");
        out = run_cmd(&["lsblk", "--json", "--bytes", "-o", &cols], None)?;
    }
    if !out.status.success() {
        let err = String::from_utf8_lossy(&out.stderr).trim().to_string();
        return Err(DeviceError::new(
            if err.is_empty() { "lsblk failed".into() } else { err },
            false,
        ));
    }
    serde_json::from_slice(&out.stdout).map_err(|e| DeviceError::new(e.to_string(), false))
}

fn val_bool(v: Option<&Value>) -> bool {
    match v {
        Some(Value::Bool(b)) => *b,
        Some(Value::Number(n)) => n.as_i64() == Some(1),
        Some(Value::String(s)) => s == "1" || s.eq_ignore_ascii_case("true"),
        _ => false,
    }
}

fn val_str<'a>(node: &'a Value, key: &str) -> &'a str {
    node.get(key).and_then(|v| v.as_str()).unwrap_or("")
}

fn val_u64(node: &Value, key: &str) -> u64 {
    match node.get(key) {
        Some(Value::Number(n)) => n.as_u64().unwrap_or(0),
        Some(Value::String(s)) => s.parse::<u64>().unwrap_or(0),
        _ => 0,
    }
}

fn mounts_of(node: &Value) -> Vec<String> {
    if let Some(Value::Array(arr)) = node.get("mountpoints") {
        return arr
            .iter()
            .filter_map(|v| v.as_str().map(String::from))
            .filter(|s| !s.is_empty())
            .collect();
    }
    if let Some(mp) = node.get("mountpoint").and_then(|v| v.as_str()) {
        if !mp.is_empty() {
            return vec![mp.to_string()];
        }
    }
    Vec::new()
}

fn is_removable(disk: &Value) -> bool {
    val_bool(disk.get("rm"))
        || val_bool(disk.get("hotplug"))
        || matches!(val_str(disk, "tran"), "usb" | "mmc")
}

fn make_device(node: &Value, disk: &Value, container: Option<&Value>, locked: bool) -> Device {
    let tran = val_str(disk, "tran");
    let kind = if val_str(disk, "type") == "rom" || val_str(node, "type") == "rom" {
        "optical"
    } else if tran == "usb" {
        "usb"
    } else if is_removable(disk) {
        "removable"
    } else {
        "internal"
    };

    let mut label = {
        let l = val_str(node, "label");
        if !l.is_empty() {
            l.to_string()
        } else {
            val_str(node, "partlabel").to_string()
        }
    };
    if let Some(cont) = container {
        if label.is_empty() {
            let cl = val_str(cont, "label");
            label = if !cl.is_empty() {
                cl.to_string()
            } else {
                val_str(cont, "partlabel").to_string()
            };
        }
    }
    if matches!(
        label.as_str(),
        "Basic data partition" | "Microsoft basic data" | "Linux filesystem"
    ) {
        label.clear();
    }

    let node_name = val_str(node, "name");
    let node_path = val_str(node, "path");
    let path = if !node_path.is_empty() {
        node_path.to_string()
    } else {
        format!("/dev/{}", node_name)
    };

    let disk_name = val_str(disk, "name");
    let disk_path = val_str(disk, "path");
    let disk_str = if !disk_path.is_empty() {
        disk_path.to_string()
    } else {
        format!("/dev/{}", disk_name)
    };

    let cont_str = if let Some(cont) = container {
        val_str(cont, "path").to_string()
    } else if locked {
        path.clone()
    } else {
        String::new()
    };

    Device {
        path,
        name: node_name.to_string(),
        label,
        fstype: val_str(node, "fstype").to_string(),
        size: val_u64(node, "size"),
        mountpoints: mounts_of(node),
        removable: is_removable(disk),
        transport: tran.to_string(),
        model: val_str(disk, "model").trim().to_string(),
        uuid: val_str(node, "uuid").to_string(),
        disk: disk_str,
        kind: kind.to_string(),
        read_only: val_bool(node.get("ro")),
        encrypted: container.is_some() || locked,
        locked,
        container: cont_str,
        children: Vec::new(),
    }
}

fn walk_lsblk(
    node: &Value,
    disk: &Value,
    container: Option<&Value>,
    out: &mut Vec<Device>,
) {
    let ntype = val_str(node, "type");
    let fstype = val_str(node, "fstype");
    let children = node
        .get("children")
        .and_then(|v| v.as_array())
        .map(Vec::as_slice)
        .unwrap_or(&[]);

    if matches!(ntype, "loop" | "zram") || (ntype == "rom" && fstype.is_empty()) {
        return;
    }
    if ENCRYPTED_FSTYPES.contains(&fstype) {
        let opened: Vec<&Value> = children
            .iter()
            .filter(|c| val_str(c, "type") == "crypt")
            .collect();
        if !opened.is_empty() {
            for c in opened {
                walk_lsblk(c, disk, Some(node), out);
            }
        } else {
            out.push(make_device(node, disk, None, true));
        }
        return;
    }
    if !children.is_empty() {
        for c in children {
            walk_lsblk(c, disk, container, out);
        }
        if matches!(ntype, "disk" | "rom") && !fstype.is_empty() && !SKIP_FSTYPES.contains(&fstype) {
            out.push(make_device(node, disk, container, false));
        }
        return;
    }
    if fstype.is_empty() || SKIP_FSTYPES.contains(&fstype) {
        return;
    }
    let parttype = val_str(node, "parttype").to_lowercase();
    if HIDDEN_PARTTYPES.contains(&parttype.as_str()) && !is_removable(disk) {
        return;
    }
    let mps = mounts_of(node);
    if mps.iter().any(|m| SYSTEM_MOUNTS.contains(&m.as_str())) {
        return;
    }
    out.push(make_device(node, disk, container, false));
}

pub fn parse_lsblk(data: &Value, show_internal: bool) -> Vec<Device> {
    let mut out = Vec::new();
    if let Some(devs) = data.get("blockdevices").and_then(|v| v.as_array()) {
        for disk in devs {
            walk_lsblk(disk, disk, None, &mut out);
        }
    }
    if !show_internal {
        out.retain(|d| d.kind != "internal");
    }
    out.sort_by(|a, b| {
        let ord = |k: &str| match k {
            "usb" => 0,
            "removable" => 1,
            "optical" => 2,
            "internal" => 3,
            _ => 9,
        };
        ord(&a.kind)
            .cmp(&ord(&b.kind))
            .then_with(|| a.disk.cmp(&b.disk))
            .then_with(|| a.path.cmp(&b.path))
    });
    out
}

pub fn network_mounts(mounts_file: Option<&Path>) -> Vec<Device> {
    let path = mounts_file.unwrap_or_else(|| Path::new("/proc/self/mounts"));
    let Ok(content) = fs::read_to_string(path) else {
        return Vec::new();
    };
    let mut out = Vec::new();
    for line in content.lines() {
        let parts: Vec<&str> = line.split_whitespace().collect();
        if parts.len() < 3 || !NETWORK_FSTYPES.contains(&parts[2]) {
            continue;
        }
        let src = parts[0].to_string();
        let mp = parts[1].replace("\\040", " ");
        let label = Path::new(&mp)
            .file_name()
            .map(|s| s.to_string_lossy().into_owned())
            .filter(|s| !s.is_empty())
            .unwrap_or_else(|| src.clone());
        out.push(Device {
            path: src.clone(),
            name: src.clone(),
            label,
            fstype: parts[2].to_string(),
            size: 0,
            mountpoints: vec![mp.clone()],
            removable: false,
            transport: "network".to_string(),
            model: src,
            uuid: mp,
            disk: String::new(),
            kind: "network".to_string(),
            read_only: false,
            encrypted: false,
            locked: false,
            container: String::new(),
            children: Vec::new(),
        });
    }
    out
}

pub fn list_devices(show_internal: bool) -> Result<Vec<Device>, DeviceError> {
    let mut devs = parse_lsblk(&lsblk()?, show_internal);
    devs.extend(network_mounts(None));
    Ok(devs)
}

// =========================================================================== udisks actions

fn udisks() -> Result<(), DeviceError> {
    if which("udisksctl").is_none() {
        return Err(DeviceError::new(
            "udisksctl not found. Install UDisks2:  sudo pacman -S udisks2",
            false,
        ));
    }
    Ok(())
}

fn friendly_error(stderr: &str, dev: Option<&Device>) -> DeviceError {
    let mut msg = stderr
        .trim()
        .lines()
        .last()
        .unwrap_or("unknown error")
        .to_string();
    let low = stderr.to_lowercase();
    let fs = dev.map(|d| d.fstype.as_str()).unwrap_or("");

    if low.contains("notauthorized") || low.contains("not authorized") {
        return DeviceError::new(
            "Permission denied by polkit. Make sure a polkit authentication agent is running \
             (e.g. polkit-kde-agent, hyprpolkitagent, lxqt-policykit or polkit-gnome).",
            false,
        );
    }
    if low.contains("hibernat")
        || low.contains("unclean")
        || low.contains("fast startup")
        || low.contains("fast restart")
    {
        return DeviceError::new(
            "Windows did not shut down cleanly (hibernation or Fast Startup is on), so the drive \
             is locked for writing. Shut Windows down fully (or disable Fast Startup), or open \
             it read-only.",
            true,
        );
    }
    if low.contains("unknown filesystem type")
        || low.contains("wrong fs type")
        || low.contains("not supported")
    {
        let hint = match fs_package(fs) {
            Some(pkg) if !pkg.contains("AUR") => format!(" Install support with:  sudo pacman -S {}", pkg),
            Some(pkg) => format!(" Install {}.", pkg),
            None => String::new(),
        };
        let fname = if fs.is_empty() {
            "unknown"
        } else {
            fs_display_name(fs)
        };
        return DeviceError::new(
            format!("No driver for the {} filesystem.{}", fname, hint),
            false,
        );
    }
    if low.contains("target is busy") || low.contains("device is busy") {
        return DeviceError::new(
            "The drive is busy: close any files, terminals or programs using it and try again.",
            false,
        );
    }
    if low.contains("bad key")
        || low.contains("wrong passphrase")
        || low.contains("no key available")
        || low.contains("failed to activate")
    {
        return DeviceError::new("Wrong passphrase.", false);
    }
    if low.contains("dirty") || low.contains("corrupt") || low.contains("fsck") {
        return DeviceError::new(
            format!(
                "The filesystem has errors ({}). Try opening it read-only, or repair it.",
                msg
            ),
            true,
        );
    }
    if let Some(idx) = msg.find("GDBus.Error:") {
        if let Some(colon) = msg[idx..].find(": ") {
            msg = msg[idx + colon + 2..].to_string();
        }
    }
    if msg.starts_with("Error ") {
        if let Some(colon) = msg.find(": ") {
            msg = msg[colon + 2..].to_string();
        }
    }
    DeviceError::new(msg, false)
}

pub fn mount(dev: &Device, read_only: bool) -> Result<String, DeviceError> {
    if dev.mounted() {
        return Ok(dev.mountpoint().unwrap_or("").to_string());
    }
    if dev.locked {
        return Err(DeviceError::new(
            "The drive is encrypted; unlock it first.",
            false,
        ));
    }
    udisks()?;
    let mut argv = vec!["udisksctl", "mount", "-b", &dev.path];
    if read_only {
        argv.extend(["-o", "ro"]);
    }
    let proc = run_cmd(&argv, None)?;
    let stdout = String::from_utf8_lossy(&proc.stdout);
    let stderr = String::from_utf8_lossy(&proc.stderr);
    let combined = format!("{}{}", stdout, stderr);

    if !proc.status.success() {
        if combined.to_lowercase().contains("already mounted") {
            for line in combined.lines() {
                if let Some(idx) = line.to_lowercase().find("already mounted at ") {
                    let rest = &line[idx + "already mounted at ".len()..];
                    return Ok(rest
                        .trim()
                        .trim_end_matches('.')
                        .trim_matches(|c| c == '`' || c == '\'')
                        .to_string());
                }
            }
            return Ok(String::new());
        }
        return Err(friendly_error(
            if stderr.is_empty() { &stdout } else { &stderr },
            Some(dev),
        ));
    }
    for line in stdout.lines() {
        if let Some(idx) = line.find(" at ") {
            if line.starts_with("Mounted ") {
                return Ok(line[idx + 4..].trim().trim_end_matches('.').to_string());
            }
        }
    }
    Err(DeviceError::new(
        format!("unexpected udisksctl output: {}", stdout.trim()),
        false,
    ))
}

pub fn unmount(dev: &Device) -> Result<(), DeviceError> {
    if !dev.mounted() {
        return Ok(());
    }
    if dev.kind == "network" {
        let mp = dev.mountpoint().unwrap_or("");
        for tool in [
            vec!["fusermount3", "-u"],
            vec!["fusermount", "-u"],
            vec!["umount"],
        ] {
            if which(tool[0]).is_some() {
                let mut argv = tool;
                argv.push(mp);
                let proc = run_cmd(&argv, None)?;
                if proc.status.success() {
                    return Ok(());
                }
                return Err(friendly_error(
                    &String::from_utf8_lossy(&proc.stderr),
                    Some(dev),
                ));
            }
        }
        return Err(DeviceError::new("no unmount tool available", false));
    }
    udisks()?;
    let proc = run_cmd(&["udisksctl", "unmount", "-b", &dev.path], None)?;
    let stderr = String::from_utf8_lossy(&proc.stderr);
    if !proc.status.success() && !stderr.to_lowercase().contains("not mounted") {
        return Err(friendly_error(&stderr, Some(dev)));
    }
    Ok(())
}

pub fn unlock(dev: &Device, passphrase: &str) -> Result<String, DeviceError> {
    udisks()?;
    let target = if dev.container.is_empty() {
        &dev.path
    } else {
        &dev.container
    };
    let proc = run_cmd(
        &["udisksctl", "unlock", "-b", target, "--key-file", "/dev/stdin"],
        Some(passphrase),
    )?;
    let stdout = String::from_utf8_lossy(&proc.stdout);
    let stderr = String::from_utf8_lossy(&proc.stderr);
    if !proc.status.success() {
        return Err(friendly_error(
            if stderr.is_empty() { &stdout } else { &stderr },
            Some(dev),
        ));
    }
    for line in stdout.lines() {
        if line.starts_with("Unlocked ") {
            if let Some(idx) = line.find(" as ") {
                return Ok(line[idx + 4..].trim().trim_end_matches('.').to_string());
            }
        }
    }
    Err(DeviceError::new(
        format!("unexpected udisksctl output: {}", stdout.trim()),
        false,
    ))
}

pub fn lock(dev: &Device) -> Result<(), DeviceError> {
    if dev.container.is_empty() {
        return Ok(());
    }
    udisks()?;
    let proc = run_cmd(&["udisksctl", "lock", "-b", &dev.container], None)?;
    let stderr = String::from_utf8_lossy(&proc.stderr);
    if !proc.status.success() && !stderr.to_lowercase().contains("not unlocked") {
        return Err(friendly_error(&stderr, Some(dev)));
    }
    Ok(())
}

pub fn eject(dev: &Device, all_devices: &[Device]) -> Result<(), DeviceError> {
    if dev.disk.is_empty() {
        return unmount(dev);
    }
    for other in all_devices {
        if other.disk == dev.disk {
            unmount(other)?;
            if other.encrypted && !other.locked {
                lock(other)?;
            }
        }
    }
    udisks()?;
    let proc = run_cmd(&["udisksctl", "power-off", "-b", &dev.disk], None)?;
    if !proc.status.success() {
        let stderr = String::from_utf8_lossy(&proc.stderr);
        if dev.kind == "optical" && which("eject").is_some() {
            let _ = run_cmd(&["eject", &dev.disk], None);
            return Ok(());
        }
        let low = stderr.to_lowercase();
        if low.contains("not supported") || low.contains("no usb") {
            return Ok(());
        }
        return Err(friendly_error(&stderr, Some(dev)));
    }
    Ok(())
}

pub fn mount_by_path<'a>(path: &str, devices: &'a [Device]) -> Option<&'a Device> {
    devices.iter().find(|d| d.path == path)
}

// =========================================================================== hotplug monitor

pub type DeviceCallback = Arc<dyn Fn(Vec<Device>, Vec<Device>) + Send + Sync>;

pub struct DeviceMonitor {
    callback: DeviceCallback,
    interval: Duration,
    show_internal: bool,
    devices: Arc<Mutex<Vec<Device>>>,
    error: Arc<Mutex<String>>,
    stop_flag: Arc<AtomicBool>,
    kick: Arc<(Mutex<bool>, Condvar)>,
    thread: Option<JoinHandle<()>>,
}

impl DeviceMonitor {
    pub fn new(callback: DeviceCallback, interval_secs: f64, show_internal: bool) -> Self {
        Self {
            callback,
            interval: Duration::from_secs_f64(interval_secs.max(0.2)),
            show_internal,
            devices: Arc::new(Mutex::new(Vec::new())),
            error: Arc::new(Mutex::new(String::new())),
            stop_flag: Arc::new(AtomicBool::new(false)),
            kick: Arc::new((Mutex::new(false), Condvar::new())),
            thread: None,
        }
    }

    pub fn devices(&self) -> Vec<Device> {
        self.devices.lock().unwrap().clone()
    }

    pub fn error(&self) -> String {
        self.error.lock().unwrap().clone()
    }

    pub fn start(&mut self) {
        if self.thread.as_ref().is_some_and(|t| !t.is_finished()) {
            return;
        }
        self.stop_flag.store(false, Ordering::Relaxed);
        let cb = self.callback.clone();
        let interval = self.interval;
        let show_internal = self.show_internal;
        let devices_arc = self.devices.clone();
        let error_arc = self.error.clone();
        let stop = self.stop_flag.clone();
        let kick = self.kick.clone();

        self.thread = Some(
            thread::Builder::new()
                .name("aether-devices".to_string())
                .spawn(move || {
                    let mut first = true;
                    while !stop.load(Ordering::Relaxed) {
                        let devs = match list_devices(show_internal) {
                            Ok(d) => {
                                error_arc.lock().unwrap().clear();
                                d
                            }
                            Err(e) => {
                                *error_arc.lock().unwrap() = e.to_string();
                                devices_arc.lock().unwrap().clone()
                            }
                        };

                        let changed = {
                            let prev = devices_arc.lock().unwrap();
                            first || signature(&devs) != signature(&prev)
                        };
                        if changed {
                            let added = {
                                let mut prev = devices_arc.lock().unwrap();
                                let old: HashSet<String> =
                                    prev.iter().map(|d| d.path.clone()).collect();
                                let added = if first {
                                    Vec::new()
                                } else {
                                    devs.iter()
                                        .filter(|d| !old.contains(&d.path))
                                        .cloned()
                                        .collect()
                                };
                                *prev = devs.clone();
                                added
                            };
                            cb(devs, added);
                            first = false;
                        }

                        let (lock, cvar) = &*kick;
                        let mut kicked = lock.lock().unwrap();
                        if !*kicked {
                            let (guard, _) = cvar.wait_timeout(kicked, interval).unwrap();
                            kicked = guard;
                        }
                        *kicked = false;
                    }
                })
                .expect("failed to spawn device monitor"),
        );
    }

    pub fn stop(&self) {
        self.stop_flag.store(true, Ordering::Relaxed);
        self.refresh();
    }

    pub fn refresh(&self) {
        let (lock, cvar) = &*self.kick;
        *lock.lock().unwrap() = true;
        cvar.notify_all();
    }
}

fn signature(devs: &[Device]) -> Vec<(&str, &str, &str, &[String], bool, u64)> {
    devs.iter()
        .map(|d| {
            (
                d.path.as_str(),
                d.label.as_str(),
                d.fstype.as_str(),
                d.mountpoints.as_slice(),
                d.locked,
                d.size,
            )
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_parse_lsblk_and_human_size() {
        assert_eq!(human_size(512), "512 B");
        assert_eq!(human_size(1500), "1.5 KB");

        let json: Value = serde_json::json!({
            "blockdevices": [{
                "name": "sdb",
                "path": "/dev/sdb",
                "type": "disk",
                "tran": "usb",
                "rm": true,
                "model": "SanDisk",
                "children": [{
                    "name": "sdb1",
                    "path": "/dev/sdb1",
                    "type": "part",
                    "fstype": "ext4",
                    "label": "BACKUP",
                    "size": 1000000000u64,
                    "mountpoints": ["/run/media/u/BACKUP"],
                    "uuid": "1234-5678"
                }]
            }]
        });
        let devs = parse_lsblk(&json, true);
        assert_eq!(devs.len(), 1);
        assert_eq!(devs[0].kind, "usb");
        assert_eq!(devs[0].display_name(), "BACKUP");
        assert!(devs[0].ejectable());
    }
}
