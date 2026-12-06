//! FreeDesktop.org Trash specification (v1.0) implementation.
//!
//! Files are moved (never copied) into the trash, so trashing is atomic and fast.
//! Items on other filesystems go to `$topdir/.Trash/$uid` or `$topdir/.Trash-$uid`,
//! exactly as file managers like Thunar, Nautilus and Dolphin expect.

use std::collections::HashSet;
use std::fmt;
use std::fs::{self, OpenOptions};
use std::io::Write;
use std::os::unix::ffi::{OsStrExt, OsStringExt};
use std::os::unix::fs::{MetadataExt, OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TrashError(pub String);

impl fmt::Display for TrashError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for TrashError {}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TrashRecord {
    pub original: String,
    pub trashed: String,
    pub info: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TrashItem {
    pub name: String,
    pub trashed: String,
    pub info: String,
    pub original: String,
    pub deleted: String,
    pub trash_dir: String,
}

impl TrashItem {
    pub fn record(&self) -> TrashRecord {
        TrashRecord {
            original: self.original.clone(),
            trashed: self.trashed.clone(),
            info: self.info.clone(),
        }
    }
}

pub fn xdg_data_home() -> PathBuf {
    if let Ok(val) = std::env::var("XDG_DATA_HOME") {
        if !val.is_empty() {
            return PathBuf::from(val);
        }
    }
    let home = std::env::var("HOME").unwrap_or_else(|_| "/".to_string());
    PathBuf::from(home).join(".local/share")
}

pub fn home_trash() -> PathBuf {
    xdg_data_home().join("Trash")
}

fn ensure(path: &Path) -> std::io::Result<()> {
    fs::create_dir_all(path)?;
    let _ = fs::set_permissions(path, fs::Permissions::from_mode(0o700));
    Ok(())
}

fn is_mount(path: &Path) -> bool {
    let Some(parent) = path.parent() else {
        return true;
    };
    let (Ok(m1), Ok(m2)) = (fs::symlink_metadata(path), fs::symlink_metadata(parent)) else {
        return false;
    };
    m1.dev() != m2.dev() || m1.ino() == m2.ino()
}

fn mount_point(path: &Path) -> PathBuf {
    let mut cur = fs::canonicalize(path).unwrap_or_else(|_| path.to_path_buf());
    while !is_mount(&cur) {
        match cur.parent() {
            Some(p) if p != cur => cur = p.to_path_buf(),
            _ => break,
        }
    }
    cur
}

fn trash_for(path: &Path) -> Result<(PathBuf, Option<PathBuf>), TrashError> {
    let home = home_trash();
    let _ = ensure(&home.join("files"));
    let _ = ensure(&home.join("info"));

    let abs = if path.is_absolute() {
        path.to_path_buf()
    } else {
        std::env::current_dir()
            .unwrap_or_else(|_| PathBuf::from("/"))
            .join(path)
    };
    let parent = abs.parent().unwrap_or_else(|| Path::new("/"));
    let parent_dev = fs::metadata(parent).map(|m| m.dev()).ok();
    let home_dev = fs::metadata(&home).map(|m| m.dev()).ok();
    if parent_dev.is_some() && parent_dev == home_dev {
        return Ok((home, None));
    }

    let top = mount_point(parent);
    let uid = unsafe { libc::geteuid() };
    let shared = top.join(".Trash");
    if let Ok(st) = fs::symlink_metadata(&shared) {
        let mode = st.mode();
        let is_dir = (mode & libc::S_IFMT) == libc::S_IFDIR;
        let is_sticky = (mode & libc::S_ISVTX) != 0;
        let is_link = st.file_type().is_symlink();
        if is_dir && is_sticky && !is_link {
            let cand = shared.join(uid.to_string());
            if ensure(&cand.join("files")).is_ok() && ensure(&cand.join("info")).is_ok() {
                return Ok((cand, Some(top)));
            }
        }
    }

    let cand = top.join(format!(".Trash-{}", uid));
    if let Err(exc) = ensure(&cand.join("files")).and_then(|()| ensure(&cand.join("info"))) {
        return Err(TrashError(format!(
            "no usable trash on {}: {}",
            top.display(),
            exc
        )));
    }
    Ok((cand, Some(top)))
}

fn quote_path_bytes(bytes: &[u8]) -> String {
    let mut out = String::with_capacity(bytes.len());
    for &b in bytes {
        let unreserved = b.is_ascii_alphanumeric()
            || matches!(b, b'/' | b'-' | b'_' | b'.' | b'~');
        if unreserved {
            out.push(b as char);
        } else {
            out.push_str(&format!("%{:02X}", b));
        }
    }
    out
}

fn unquote_bytes(input: &[u8]) -> Vec<u8> {
    let mut out = Vec::with_capacity(input.len());
    let mut i = 0;
    while i < input.len() {
        if input[i] == b'%' && i + 2 < input.len() {
            if let (Some(h), Some(l)) = (
                (input[i + 1] as char).to_digit(16),
                (input[i + 2] as char).to_digit(16),
            ) {
                out.push(((h << 4) | l) as u8);
                i += 3;
                continue;
            }
        }
        out.push(input[i]);
        i += 1;
    }
    out
}

fn format_deletion_date() -> String {
    unsafe {
        let now = libc::time(std::ptr::null_mut());
        let mut tm: libc::tm = std::mem::zeroed();
        libc::localtime_r(&now, &mut tm);
        format!(
            "{:04}-{:02}-{:02}T{:02}:{:02}:{:02}",
            tm.tm_year + 1900,
            tm.tm_mon + 1,
            tm.tm_mday,
            tm.tm_hour,
            tm.tm_min,
            tm.tm_sec
        )
    }
}

fn relative_path(path: &Path, base: &Path) -> PathBuf {
    let path_comps: Vec<_> = path.components().collect();
    let base_comps: Vec<_> = base.components().collect();
    let mut common = 0;
    while common < path_comps.len()
        && common < base_comps.len()
        && path_comps[common] == base_comps[common]
    {
        common += 1;
    }
    let mut rel = PathBuf::new();
    for _ in common..base_comps.len() {
        rel.push("..");
    }
    for comp in &path_comps[common..] {
        rel.push(comp.as_os_str());
    }
    if rel.as_os_str().is_empty() {
        PathBuf::from(".")
    } else {
        rel
    }
}

fn lexists(path: &Path) -> bool {
    fs::symlink_metadata(path).is_ok()
}

pub fn put(path: &Path) -> Result<TrashRecord, TrashError> {
    let abs = if path.is_absolute() {
        path.to_path_buf()
    } else {
        std::env::current_dir()
            .unwrap_or_else(|_| PathBuf::from("/"))
            .join(path)
    };
    if !lexists(&abs) {
        return Err(TrashError(format!("{}: no such file", abs.display())));
    }

    let (trash, top) = trash_for(&abs)?;
    let files = trash.join("files");
    let info = trash.join("info");

    let base = abs
        .file_name()
        .map(|s| s.to_string_lossy().into_owned())
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| "root".to_string());

    let stored = match &top {
        None => abs.clone(),
        Some(t) => relative_path(&abs, t),
    };
    let body = format!(
        "[Trash Info]\nPath={}\nDeletionDate={}\n",
        quote_path_bytes(stored.as_os_str().as_bytes()),
        format_deletion_date()
    );

    let (stem, ext) = match base.rsplit_once('.') {
        Some((s, e)) if !s.is_empty() => (s.to_string(), format!(".{}", e)),
        _ => (base.clone(), String::new()),
    };

    let mut n = 1usize;
    let (mut info_file, info_path, name) = loop {
        let cand_name = if n == 1 {
            base.clone()
        } else {
            format!("{}.{}{}", stem, n, ext)
        };
        let ipath = info.join(format!("{}.trashinfo", cand_name));
        match OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&ipath)
        {
            Ok(fh) => {
                if lexists(&files.join(&cand_name)) {
                    drop(fh);
                    let _ = fs::remove_file(&ipath);
                    n += 1;
                    continue;
                }
                break (fh, ipath, cand_name);
            }
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => {
                n += 1;
                continue;
            }
            Err(e) => {
                return Err(TrashError(format!("{}: {}", base, e)));
            }
        }
    };

    let target = files.join(&name);
    let move_res = (|| -> std::io::Result<()> {
        info_file.write_all(body.as_bytes())?;
        drop(info_file);
        fs::rename(&abs, &target)?;
        Ok(())
    })();

    if let Err(exc) = move_res {
        let _ = fs::remove_file(&info_path);
        if exc.raw_os_error() == Some(libc::EXDEV) {
            return Err(TrashError("cannot trash across filesystems".to_string()));
        }
        return Err(TrashError(format!("{}: {}", base, exc)));
    }

    Ok(TrashRecord {
        original: abs.to_string_lossy().into_owned(),
        trashed: target.to_string_lossy().into_owned(),
        info: info_path.to_string_lossy().into_owned(),
    })
}

pub fn restore(rec: &TrashRecord) -> Result<(), TrashError> {
    let orig = Path::new(&rec.original);
    if lexists(orig) {
        return Err(TrashError(format!("{} already exists", rec.original)));
    }
    if let Some(parent) = orig.parent() {
        fs::create_dir_all(parent).map_err(|e| TrashError(e.to_string()))?;
    }
    fs::rename(&rec.trashed, orig).map_err(|e| TrashError(e.to_string()))?;
    let _ = fs::remove_file(&rec.info);
    Ok(())
}

pub fn read_info(info_path: &Path) -> Option<String> {
    let bytes = fs::read(info_path).ok()?;
    for line in bytes.split(|&b| b == b'\n') {
        let line = line.strip_suffix(b"\r").unwrap_or(line);
        if let Some(rest) = line.strip_prefix(b"Path=") {
            let decoded = unquote_bytes(rest);
            return Some(
                std::ffi::OsString::from_vec(decoded)
                    .to_string_lossy()
                    .into_owned(),
            );
        }
    }
    None
}

// =========================================================================== browsing the trash

fn parse_info(info_path: &Path) -> (Option<String>, String) {
    let Ok(bytes) = fs::read(info_path) else {
        return (None, String::new());
    };
    let mut path = None;
    let mut date = String::new();
    for line in bytes.split(|&b| b == b'\n') {
        let line = line.strip_suffix(b"\r").unwrap_or(line);
        if let Some(rest) = line.strip_prefix(b"Path=") {
            let trimmed = trim_ascii(rest);
            let decoded = unquote_bytes(trimmed);
            path = Some(
                std::ffi::OsString::from_vec(decoded)
                    .to_string_lossy()
                    .into_owned(),
            );
        } else if let Some(rest) = line.strip_prefix(b"DeletionDate=") {
            date = String::from_utf8_lossy(trim_ascii(rest)).into_owned();
        }
    }
    (path, date)
}

fn trim_ascii(mut s: &[u8]) -> &[u8] {
    while let Some(&b) = s.first() {
        if b.is_ascii_whitespace() {
            s = &s[1..];
        } else {
            break;
        }
    }
    while let Some(&b) = s.last() {
        if b.is_ascii_whitespace() {
            s = &s[..s.len() - 1];
        } else {
            break;
        }
    }
    s
}

/// The home trash plus per-volume trash directories of mounted filesystems.
pub fn trash_dirs() -> Vec<PathBuf> {
    let mut dirs = vec![home_trash()];
    let mut seen: HashSet<PathBuf> = dirs.iter().cloned().collect();
    let uid = unsafe { libc::geteuid() };

    let mounts: Vec<String> = fs::read_to_string("/proc/self/mounts")
        .map(|content| {
            content
                .lines()
                .filter_map(|ln| ln.split_whitespace().nth(1))
                .map(|m| m.replace("\\040", " "))
                .collect()
        })
        .unwrap_or_default();

    for top in mounts {
        if top == "/"
            || top.starts_with("/proc")
            || top.starts_with("/sys")
            || top.starts_with("/dev")
            || top.starts_with("/run/user")
        {
            continue;
        }
        let top_path = Path::new(&top);
        for cand in [
            top_path.join(".Trash").join(uid.to_string()),
            top_path.join(format!(".Trash-{}", uid)),
        ] {
            if cand.join("files").is_dir() && seen.insert(cand.clone()) {
                dirs.push(cand);
            }
        }
    }
    dirs
}

pub fn list_items() -> Vec<TrashItem> {
    let home = home_trash();
    let mut items = Vec::new();
    for tdir in trash_dirs() {
        let files = tdir.join("files");
        let info = tdir.join("info");
        let top: Option<String> = if tdir == home {
            None
        } else {
            let s = tdir.to_string_lossy();
            let trimmed = s.trim_end_matches('/');
            let base = trimmed
                .rsplit_once("/.Trash")
                .map(|(prefix, _)| if prefix.is_empty() { "/" } else { prefix })
                .unwrap_or("/");
            Some(base.to_string())
        };

        let Ok(entries) = fs::read_dir(&files) else {
            continue;
        };
        for entry in entries.flatten() {
            let name = entry.file_name().to_string_lossy().into_owned();
            let ipath = info.join(format!("{}.trashinfo", name));
            let (orig_opt, date) = parse_info(&ipath);
            let orig = match orig_opt {
                None => name.clone(),
                Some(o) => {
                    if let Some(ref t) = top {
                        if !Path::new(&o).is_absolute() {
                            Path::new(t).join(&o).to_string_lossy().into_owned()
                        } else {
                            o
                        }
                    } else {
                        o
                    }
                }
            };
            items.push(TrashItem {
                name: name.clone(),
                trashed: files.join(&name).to_string_lossy().into_owned(),
                info: ipath.to_string_lossy().into_owned(),
                original: orig,
                deleted: date,
                trash_dir: tdir.to_string_lossy().into_owned(),
            });
        }
    }
    items.sort_by(|a, b| b.deleted.cmp(&a.deleted));
    items
}

pub fn count() -> usize {
    trash_dirs()
        .into_iter()
        .filter_map(|tdir| fs::read_dir(tdir.join("files")).ok())
        .map(|entries| entries.count())
        .sum()
}

pub fn restore_item(item: &TrashItem, destination: Option<&str>) -> Result<String, TrashError> {
    let target = destination.unwrap_or(&item.original).to_string();
    let target_path = Path::new(&target);
    if lexists(target_path) {
        let name = target_path
            .file_name()
            .map(|s| s.to_string_lossy().into_owned())
            .unwrap_or_default();
        let parent = target_path
            .parent()
            .map(|p| p.display().to_string())
            .unwrap_or_default();
        return Err(TrashError(format!(
            "“{}” already exists in {}",
            name, parent
        )));
    }
    restore(&TrashRecord {
        original: target.clone(),
        trashed: item.trashed.clone(),
        info: item.info.clone(),
    })?;
    Ok(target)
}

pub fn delete_item(item: &TrashItem) -> std::io::Result<()> {
    let trashed = Path::new(&item.trashed);
    if let Ok(meta) = fs::symlink_metadata(trashed) {
        if meta.is_dir() && !meta.file_type().is_symlink() {
            fs::remove_dir_all(trashed)?;
        } else {
            fs::remove_file(trashed)?;
        }
    }
    let _ = fs::remove_file(&item.info);
    Ok(())
}

pub fn empty(cancel: Option<&AtomicBool>) -> Vec<String> {
    let mut errors = Vec::new();
    for item in list_items() {
        if cancel.is_some_and(|c| c.load(Ordering::Relaxed)) {
            break;
        }
        if let Err(exc) = delete_item(&item) {
            errors.push(format!("{}: {}", item.name, exc));
        }
    }
    errors
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_quote_unquote_roundtrip() {
        let sample = "/home/user/My File (100%).txt";
        let encoded = quote_path_bytes(sample.as_bytes());
        assert_eq!(encoded, "/home/user/My%20File%20%28100%25%29.txt");
        let decoded = unquote_bytes(encoded.as_bytes());
        assert_eq!(String::from_utf8(decoded).unwrap(), sample);
    }

    #[test]
    fn test_put_and_restore() {
        let tmp = tempfile::tempdir().unwrap();
        let orig_xdg = std::env::var_os("XDG_DATA_HOME");
        std::env::set_var("XDG_DATA_HOME", tmp.path().join("data"));

        let src_file = tmp.path().join("hello.txt");
        fs::write(&src_file, b"world").unwrap();

        let rec = put(&src_file).unwrap();
        assert!(!src_file.exists());
        assert!(Path::new(&rec.trashed).exists());
        assert!(Path::new(&rec.info).exists());
        assert_eq!(read_info(Path::new(&rec.info)).as_deref(), Some(src_file.to_str().unwrap()));

        restore(&rec).unwrap();
        assert!(src_file.exists());
        assert_eq!(fs::read_to_string(&src_file).unwrap(), "world");

        match orig_xdg {
            Some(v) => std::env::set_var("XDG_DATA_HOME", v),
            None => std::env::remove_var("XDG_DATA_HOME"),
        }
    }
}
