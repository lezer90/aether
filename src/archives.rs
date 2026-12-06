//! Create and extract archives.
//!
//! ZIP and tar (gz/bz2/xz) use native Rust crates (`zip`, `tar`, `flate2`, `bzip2`, `xz2`);
//! everything else (7z, rar, zst, iso, cab, ...) is delegated to `bsdtar` or `7z`.
//! Extraction always refuses entries that would escape the target folder.

use crate::fileops::{unique_name, Cancelled, JobContext};
use bzip2::read::BzDecoder;
use bzip2::write::BzEncoder;
use flate2::read::GzDecoder;
use flate2::write::GzEncoder;
use sha1::{Digest, Sha1};
use std::collections::HashMap;
use std::fmt;
use std::fs::{self, File};
use std::io::{self, Read, Write};
use std::os::unix::fs::{MetadataExt, PermissionsExt};
use std::path::{Component, Path, PathBuf};
use std::process::Command;
use std::sync::atomic::Ordering;
use std::sync::{LazyLock, Mutex};
use tar::{Archive as TarArchive, Builder as TarBuilder};
use tempfile::TempDir;
use xz2::read::XzDecoder;
use xz2::write::XzEncoder;
use zip::write::SimpleFileOptions;
use zip::{CompressionMethod, ZipArchive, ZipWriter};

pub const EXTRACTABLE: &[&str] = &[
    ".zip", ".jar", ".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz", ".tar.zst",
    ".tzst", ".7z", ".rar", ".gz", ".xz", ".bz2", ".zst", ".iso", ".cab", ".apk", ".deb", ".rpm",
    ".cpio", ".lzma", ".lz4", ".pkg.tar.zst", ".whl", ".epub", ".xpi", ".crx",
];

pub const FORMATS: &[(&str, &str)] = &[
    ("ZIP (.zip)", ".zip"),
    ("Tar gzip (.tar.gz)", ".tar.gz"),
    ("Tar xz (.tar.xz)", ".tar.xz"),
    ("Tar zstd (.tar.zst)", ".tar.zst"),
    ("7-Zip (.7z)", ".7z"),
];

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ArchiveError {
    Cancelled,
    Message(String),
}

impl ArchiveError {
    pub fn msg(s: impl Into<String>) -> Self {
        Self::Message(s.into())
    }
}

impl fmt::Display for ArchiveError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Cancelled => f.write_str("Cancelled"),
            Self::Message(s) => f.write_str(s),
        }
    }
}

impl std::error::Error for ArchiveError {}

impl From<Cancelled> for ArchiveError {
    fn from(_: Cancelled) -> Self {
        Self::Cancelled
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

pub fn is_archive(path: &str) -> bool {
    let low = path.to_lowercase();
    EXTRACTABLE.iter().any(|ext| low.ends_with(ext))
}

pub fn archive_stem(path: &str) -> String {
    let name = Path::new(path)
        .file_name()
        .map(|s| s.to_string_lossy().into_owned())
        .unwrap_or_default();
    let low = name.to_lowercase();
    let mut exts: Vec<&str> = EXTRACTABLE.to_vec();
    exts.sort_by_key(|e| std::cmp::Reverse(e.len()));
    for ext in exts {
        if low.ends_with(ext) && name.len() > ext.len() {
            return name[..name.len() - ext.len()].to_string();
        }
    }
    match name.rsplit_once('.') {
        Some((stem, _)) if !stem.is_empty() => stem.to_string(),
        _ => name,
    }
}

fn safe_target(root: &Path, member: &str) -> Result<PathBuf, ArchiveError> {
    let member_path = Path::new(member);
    let mut rel = PathBuf::new();
    for comp in member_path.components() {
        match comp {
            Component::Normal(s) => rel.push(s),
            Component::CurDir => {}
            Component::ParentDir => {
                if !rel.pop() {
                    return Err(ArchiveError::msg(format!(
                        "Unsafe path in archive: {}",
                        member
                    )));
                }
            }
            Component::RootDir | Component::Prefix(_) => {
                return Err(ArchiveError::msg(format!(
                    "Unsafe path in archive: {}",
                    member
                )));
            }
        }
    }
    let root_real = fs::canonicalize(root).unwrap_or_else(|_| root.to_path_buf());
    let joined = root_real.join(&rel);
    if !(joined == root_real || joined.starts_with(&root_real)) {
        return Err(ArchiveError::msg(format!(
            "Unsafe path in archive: {}",
            member
        )));
    }
    Ok(joined)
}

pub fn available_formats() -> Vec<(&'static str, &'static str)> {
    let mut out = Vec::new();
    for &(label, ext) in FORMATS {
        if ext == ".tar.zst" && (which("zstd").is_none() || which("tar").is_none()) {
            continue;
        }
        if ext == ".7z" && which("7z").is_none() {
            continue;
        }
        out.push((label, ext));
    }
    out
}

fn is_zip_ext(low: &str) -> bool {
    [".zip", ".jar", ".whl", ".apk", ".epub", ".xpi", ".crx"]
        .iter()
        .any(|e| low.ends_with(e))
}

fn is_tar_ext(low: &str) -> bool {
    [".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz"]
        .iter()
        .any(|e| low.ends_with(e))
}

// =========================================================================== extract

/// Extract into `dest_parent/<archive name>/` (or directly). Returns the output folder.
pub fn extract(
    archive: &Path,
    dest_parent: &Path,
    job: Option<&JobContext>,
    own_folder: bool,
) -> Result<PathBuf, ArchiveError> {
    let out = if own_folder {
        let stem = archive_stem(&archive.to_string_lossy());
        dest_parent.join(unique_name(dest_parent, &stem))
    } else {
        dest_parent.to_path_buf()
    };
    fs::create_dir_all(&out).map_err(|e| ArchiveError::msg(e.to_string()))?;

    let low = archive.to_string_lossy().to_lowercase();
    let res = if is_zip_ext(&low) {
        extract_zip(archive, &out, job)
    } else if is_tar_ext(&low) {
        extract_tar(archive, &out, job)
    } else {
        extract_external(archive, &out)
    };

    if let Err(e) = res {
        return match e {
            ArchiveError::Cancelled => Err(ArchiveError::Cancelled),
            ArchiveError::Message(msg) => {
                let name = archive
                    .file_name()
                    .map(|s| s.to_string_lossy().into_owned())
                    .unwrap_or_default();
                Err(ArchiveError::msg(format!("{}: {}", name, msg)))
            }
        };
    }

    if own_folder {
        Ok(flatten_single_folder(&out))
    } else {
        Ok(out)
    }
}

fn flatten_single_folder(out: &Path) -> PathBuf {
    let Ok(entries) = fs::read_dir(out) else {
        return out.to_path_buf();
    };
    let names: Vec<String> = entries
        .flatten()
        .map(|e| e.file_name().to_string_lossy().into_owned())
        .collect();
    if names.len() == 1 {
        let inner = out.join(&names[0]);
        if let Ok(meta) = fs::symlink_metadata(&inner) {
            if meta.is_dir() && !meta.file_type().is_symlink() {
                let parent = out.parent().unwrap_or_else(|| Path::new("."));
                let final_path = parent.join(&names[0]);
                if fs::symlink_metadata(&final_path).is_err() || final_path == out {
                    let tmp = PathBuf::from(format!("{}.aether-tmp", out.display()));
                    if fs::rename(&inner, &tmp).is_ok() {
                        let _ = fs::remove_dir(out);
                        let target = if fs::symlink_metadata(&final_path).is_err() {
                            final_path
                        } else {
                            out.to_path_buf()
                        };
                        if fs::rename(&tmp, &target).is_ok() {
                            return target;
                        }
                    }
                }
            }
        }
    }
    out.to_path_buf()
}

fn extract_zip(archive: &Path, out: &Path, job: Option<&JobContext>) -> Result<(), ArchiveError> {
    let file = File::open(archive).map_err(|e| ArchiveError::msg(e.to_string()))?;
    let mut zf = ZipArchive::new(file).map_err(|e| ArchiveError::msg(e.to_string()))?;

    if let Some(j) = job {
        let mut total = 0u64;
        for i in 0..zf.len() {
            if let Ok(entry) = zf.by_index_raw(i) {
                total += entry.size();
            }
        }
        j.total_bytes.store(total, Ordering::Relaxed);
    }

    for i in 0..zf.len() {
        if let Some(j) = job {
            j.check()?;
        }
        let mut entry = zf.by_index(i).map_err(|e| ArchiveError::msg(e.to_string()))?;
        let name = entry.name().to_string();
        if let Some(j) = job {
            *j.current.lock().unwrap() = name.clone();
        }
        let target = safe_target(out, &name)?;
        if entry.is_dir() {
            fs::create_dir_all(&target).map_err(|e| ArchiveError::msg(e.to_string()))?;
        } else {
            if let Some(parent) = target.parent() {
                fs::create_dir_all(parent).map_err(|e| ArchiveError::msg(e.to_string()))?;
            }
            let mut fout = File::create(&target).map_err(|e| ArchiveError::msg(e.to_string()))?;
            io::copy(&mut entry, &mut fout).map_err(|e| ArchiveError::msg(e.to_string()))?;
            if let Some(mode) = entry.unix_mode() {
                let perm = mode & 0o777;
                if perm != 0 {
                    let _ = fs::set_permissions(&target, fs::Permissions::from_mode(perm));
                }
            }
        }
        if let Some(j) = job {
            j.done_bytes.fetch_add(entry.size(), Ordering::Relaxed);
        }
    }
    Ok(())
}

fn open_tar_reader(archive: &Path) -> Result<Box<dyn Read>, ArchiveError> {
    let file = File::open(archive).map_err(|e| ArchiveError::msg(e.to_string()))?;
    let low = archive.to_string_lossy().to_lowercase();
    if low.ends_with(".tar.gz") || low.ends_with(".tgz") {
        Ok(Box::new(GzDecoder::new(file)))
    } else if low.ends_with(".tar.bz2") || low.ends_with(".tbz2") {
        Ok(Box::new(BzDecoder::new(file)))
    } else if low.ends_with(".tar.xz") || low.ends_with(".txz") {
        Ok(Box::new(XzDecoder::new(file)))
    } else {
        Ok(Box::new(file))
    }
}

fn extract_tar(archive: &Path, out: &Path, job: Option<&JobContext>) -> Result<(), ArchiveError> {
    let reader = open_tar_reader(archive)?;
    let mut tf = TarArchive::new(reader);
    let entries = tf.entries().map_err(|e| ArchiveError::msg(e.to_string()))?;

    for entry_res in entries {
        if let Some(j) = job {
            j.check()?;
        }
        let mut entry = entry_res.map_err(|e| ArchiveError::msg(e.to_string()))?;
        let path_str = entry
            .path()
            .map_err(|e| ArchiveError::msg(e.to_string()))?
            .to_string_lossy()
            .into_owned();
        if let Some(j) = job {
            *j.current.lock().unwrap() = path_str.clone();
        }
        let target = safe_target(out, &path_str)?;
        if let Ok(Some(link_name)) = entry.link_name() {
            let link_str = link_name.to_string_lossy();
            let parent_rel = Path::new(&path_str)
                .parent()
                .unwrap_or_else(|| Path::new(""));
            let combined = parent_rel.join(link_str.as_ref());
            safe_target(out, &combined.to_string_lossy())?;
        }
        let sz = entry.size();
        entry
            .unpack(&target)
            .map_err(|e| ArchiveError::msg(e.to_string()))?;
        if let Some(j) = job {
            j.done_bytes.fetch_add(sz, Ordering::Relaxed);
        }
    }
    Ok(())
}

fn extract_external(archive: &Path, out: &Path) -> Result<(), ArchiveError> {
    let arc_str = archive.to_string_lossy().into_owned();
    let out_str = out.to_string_lossy().into_owned();
    let output = if which("bsdtar").is_some() {
        Command::new("bsdtar")
            .args(["-xf", &arc_str, "-C", &out_str])
            .output()
    } else if which("7z").is_some() {
        Command::new("7z")
            .args(["x", "-y", &format!("-o{}", out_str), &arc_str])
            .output()
    } else {
        return Err(ArchiveError::msg(
            "Install libarchive (bsdtar) or 7zip to extract this format",
        ));
    }
    .map_err(|e| ArchiveError::msg(e.to_string()))?;

    if !output.status.success() {
        let stderr = String::from_utf8_lossy(&output.stderr);
        let stdout = String::from_utf8_lossy(&output.stdout);
        let combined = if !stderr.trim().is_empty() {
            stderr.trim()
        } else {
            stdout.trim()
        };
        let last_line = combined.lines().last().unwrap_or("extraction failed");
        return Err(ArchiveError::msg(last_line));
    }
    Ok(())
}

// =========================================================================== compress

fn common_base(paths: &[PathBuf]) -> PathBuf {
    let abs: Vec<PathBuf> = paths
        .iter()
        .map(|p| {
            if p.is_absolute() {
                p.clone()
            } else {
                std::env::current_dir().unwrap_or_default().join(p)
            }
        })
        .collect();
    if abs.len() <= 1 {
        return abs
            .first()
            .and_then(|p| p.parent())
            .unwrap_or_else(|| Path::new("/"))
            .to_path_buf();
    }
    let mut common: Vec<_> = abs[0].components().collect();
    for p in &abs[1..] {
        let comps: Vec<_> = p.components().collect();
        let mut n = 0;
        while n < common.len() && n < comps.len() && common[n] == comps[n] {
            n += 1;
        }
        common.truncate(n);
    }
    let mut common_path = PathBuf::new();
    for c in common {
        common_path.push(c.as_os_str());
    }
    if abs.iter().any(|p| p == &common_path) {
        common_path
            .parent()
            .unwrap_or_else(|| Path::new("/"))
            .to_path_buf()
    } else {
        common_path
    }
}

fn relpath(path: &Path, base: &Path) -> PathBuf {
    path.strip_prefix(base)
        .map(|p| p.to_path_buf())
        .unwrap_or_else(|_| path.to_path_buf())
}

/// Create `archive` from `paths` (relative to their common parent).
pub fn compress(
    paths: &[PathBuf],
    archive: &Path,
    job: Option<&JobContext>,
) -> Result<PathBuf, ArchiveError> {
    if fs::symlink_metadata(archive).is_ok() {
        let name = archive
            .file_name()
            .map(|s| s.to_string_lossy().into_owned())
            .unwrap_or_default();
        return Err(ArchiveError::msg(format!("{} already exists", name)));
    }
    if paths.is_empty() {
        return Err(ArchiveError::msg("No files to compress"));
    }

    let base = common_base(paths);
    let low = archive.to_string_lossy().to_lowercase();
    let tmp = PathBuf::from(format!("{}.aether-part", archive.display()));

    let mut files: Vec<(PathBuf, String)> = Vec::new();
    for p in paths {
        let abs = if p.is_absolute() {
            p.clone()
        } else {
            std::env::current_dir().unwrap_or_default().join(p)
        };
        if let Ok(meta) = fs::symlink_metadata(&abs) {
            if meta.is_dir() && !meta.file_type().is_symlink() {
                files.push((abs.clone(), relpath(&abs, &base).to_string_lossy().into_owned()));
                let mut stack = vec![abs];
                while let Some(cur) = stack.pop() {
                    let Ok(entries) = fs::read_dir(&cur) else {
                        continue;
                    };
                    let mut children: Vec<PathBuf> = entries.flatten().map(|e| e.path()).collect();
                    children.sort();
                    for child in children {
                        files.push((
                            child.clone(),
                            relpath(&child, &base).to_string_lossy().into_owned(),
                        ));
                        if fs::symlink_metadata(&child)
                            .is_ok_and(|m| m.is_dir() && !m.file_type().is_symlink())
                        {
                            stack.push(child);
                        }
                    }
                }
            } else {
                files.push((abs.clone(), relpath(&abs, &base).to_string_lossy().into_owned()));
            }
        }
    }

    if let Some(j) = job {
        let total: u64 = files
            .iter()
            .filter_map(|(f, _)| fs::symlink_metadata(f).ok())
            .filter(|m| m.is_file() && !m.file_type().is_symlink())
            .map(|m| m.len())
            .sum();
        j.total_bytes.store(total, Ordering::Relaxed);
    }

    let res: Result<(), ArchiveError> = (|| {
        if low.ends_with(".zip") {
            let fout = File::create(&tmp).map_err(|e| ArchiveError::msg(e.to_string()))?;
            let mut zw = ZipWriter::new(fout);
            let opts = SimpleFileOptions::default().compression_method(CompressionMethod::Deflated);
            for (full, rel) in &files {
                if let Some(j) = job {
                    j.check()?;
                    *j.current.lock().unwrap() = rel.clone();
                }
                let meta = fs::symlink_metadata(full).map_err(|e| ArchiveError::msg(e.to_string()))?;
                let file_opts = opts.unix_permissions(meta.permissions().mode() & 0o777);
                if meta.is_dir() {
                    zw.add_directory(format!("{}/", rel.trim_end_matches('/')), file_opts)
                        .map_err(|e| ArchiveError::msg(e.to_string()))?;
                } else if meta.is_file() {
                    zw.start_file(rel, file_opts)
                        .map_err(|e| ArchiveError::msg(e.to_string()))?;
                    let mut fin = File::open(full).map_err(|e| ArchiveError::msg(e.to_string()))?;
                    io::copy(&mut fin, &mut zw).map_err(|e| ArchiveError::msg(e.to_string()))?;
                    if let Some(j) = job {
                        j.done_bytes.fetch_add(meta.len(), Ordering::Relaxed);
                    }
                }
            }
            zw.finish().map_err(|e| ArchiveError::msg(e.to_string()))?;
        } else if low.ends_with(".tar.gz")
            || low.ends_with(".tar.xz")
            || low.ends_with(".tar.bz2")
            || low.ends_with(".tar")
        {
            let fout = File::create(&tmp).map_err(|e| ArchiveError::msg(e.to_string()))?;
            let writer: Box<dyn Write> = if low.ends_with(".tar.gz") {
                Box::new(GzEncoder::new(fout, flate2::Compression::default()))
            } else if low.ends_with(".tar.xz") {
                Box::new(XzEncoder::new(fout, 6))
            } else if low.ends_with(".tar.bz2") {
                Box::new(BzEncoder::new(fout, bzip2::Compression::default()))
            } else {
                Box::new(fout)
            };
            let mut tb = TarBuilder::new(writer);
            for (full, rel) in &files {
                if let Some(j) = job {
                    j.check()?;
                    *j.current.lock().unwrap() = rel.clone();
                }
                let meta = fs::symlink_metadata(full).map_err(|e| ArchiveError::msg(e.to_string()))?;
                if meta.is_dir() {
                    tb.append_dir(rel, full)
                        .map_err(|e| ArchiveError::msg(e.to_string()))?;
                } else {
                    tb.append_path_with_name(full, rel)
                        .map_err(|e| ArchiveError::msg(e.to_string()))?;
                    if let Some(j) = job {
                        if meta.is_file() {
                            j.done_bytes.fetch_add(meta.len(), Ordering::Relaxed);
                        }
                    }
                }
            }
            let writer = tb.into_inner().map_err(|e| ArchiveError::msg(e.to_string()))?;
            drop(writer);
        } else if low.ends_with(".tar.zst") {
            let rels: Vec<String> = paths
                .iter()
                .map(|p| {
                    let abs = if p.is_absolute() {
                        p.clone()
                    } else {
                        std::env::current_dir().unwrap_or_default().join(p)
                    };
                    relpath(&abs, &base).to_string_lossy().into_owned()
                })
                .collect();
            let mut cmd = Command::new("tar");
            cmd.args([
                "--zstd",
                "-cf",
                &tmp.to_string_lossy(),
                "-C",
                &base.to_string_lossy(),
                "--",
            ]);
            cmd.args(&rels);
            let out = cmd.output().map_err(|e| ArchiveError::msg(e.to_string()))?;
            if !out.status.success() {
                let err = String::from_utf8_lossy(&out.stderr);
                return Err(ArchiveError::msg(if err.trim().is_empty() {
                    "tar failed"
                } else {
                    err.trim()
                }));
            }
        } else if low.ends_with(".7z") {
            let rels: Vec<String> = paths
                .iter()
                .map(|p| {
                    let abs = if p.is_absolute() {
                        p.clone()
                    } else {
                        std::env::current_dir().unwrap_or_default().join(p)
                    };
                    relpath(&abs, &base).to_string_lossy().into_owned()
                })
                .collect();
            let mut cmd = Command::new("7z");
            cmd.current_dir(&base);
            cmd.args(["a", "-t7z", &tmp.to_string_lossy()]);
            cmd.args(&rels);
            let out = cmd.output().map_err(|e| ArchiveError::msg(e.to_string()))?;
            if !out.status.success() {
                let err = String::from_utf8_lossy(&out.stderr);
                return Err(ArchiveError::msg(if err.trim().is_empty() {
                    "7z failed"
                } else {
                    err.trim()
                }));
            }
        } else {
            return Err(ArchiveError::msg("Unsupported archive format"));
        }
        fs::rename(&tmp, archive).map_err(|e| ArchiveError::msg(e.to_string()))?;
        Ok(())
    })();

    if res.is_err() {
        let _ = fs::remove_file(&tmp);
    }
    res.map(|()| archive.to_path_buf())
}

// =========================================================================== virtual archive browsing

pub const ARCHIVE_URI_PREFIX: &str = "archive://";
pub const BROWSABLE_ARCHIVES: &[&str] = &[
    ".zip", ".jar", ".whl", ".apk", ".epub", ".xpi", ".crx", ".tar", ".tar.gz", ".tgz", ".tar.bz2",
    ".tbz2", ".tar.xz", ".txz", ".tar.zst", ".tzst", ".pkg.tar.zst", ".rar", ".7z",
];

#[derive(Debug, Clone, PartialEq)]
pub struct ArchiveEntry {
    pub name: String,
    pub inner_path: String,
    pub is_dir: bool,
    pub size: u64,
    pub mtime: f64,
}

type CacheKey = (String, i64, u64);
static LIST_CACHE: LazyLock<Mutex<HashMap<CacheKey, Vec<ArchiveEntry>>>> =
    LazyLock::new(|| Mutex::new(HashMap::new()));

pub fn is_browsable_archive(path: &str) -> bool {
    let low = path.to_lowercase();
    BROWSABLE_ARCHIVES.iter().any(|e| low.ends_with(e))
}

pub fn make_archive_uri(archive_path: &Path, inner_path: &str) -> String {
    let arc = if archive_path.is_absolute() {
        archive_path.to_path_buf()
    } else {
        std::env::current_dir()
            .unwrap_or_default()
            .join(archive_path)
    };
    let inner = inner_path.trim_matches('/');
    if inner.is_empty() {
        format!("{}{}", ARCHIVE_URI_PREFIX, arc.display())
    } else {
        format!("{}{}#{}", ARCHIVE_URI_PREFIX, arc.display(), inner)
    }
}

pub fn parse_archive_uri(uri: &str) -> Option<(PathBuf, String)> {
    let body = uri.strip_prefix(ARCHIVE_URI_PREFIX)?;
    let (arc_str, inner) = match body.split_once('#') {
        Some((a, i)) => (a, i.trim_matches('/')),
        None => (body, ""),
    };
    let p = Path::new(arc_str);
    let abs = if p.is_absolute() {
        p.to_path_buf()
    } else {
        std::env::current_dir().unwrap_or_default().join(p)
    };
    Some((abs, inner.to_string()))
}

fn norm_inner(p: &str) -> String {
    let replaced = p.replace('\\', "/");
    let trimmed = replaced.trim_matches('/');
    let parts: Vec<&str> = trimmed
        .split('/')
        .filter(|s| !s.is_empty() && *s != ".")
        .collect();
    if parts.contains(&"..") {
        return String::new();
    }
    parts.join("/")
}

fn entry_basename(inner: &str) -> String {
    inner
        .rsplit_once('/')
        .map(|(_, b)| b.to_string())
        .unwrap_or_else(|| inner.to_string())
}

pub fn list_archive(archive_path: &Path) -> Result<Vec<ArchiveEntry>, ArchiveError> {
    let arc = if archive_path.is_absolute() {
        archive_path.to_path_buf()
    } else {
        std::env::current_dir()
            .unwrap_or_default()
            .join(archive_path)
    };
    let st = fs::metadata(&arc).map_err(|e| ArchiveError::msg(e.to_string()))?;
    let mtime_ns = st.mtime() * 1_000_000_000 + st.mtime_nsec();
    let key = (arc.display().to_string(), mtime_ns, st.len());

    {
        let cache = LIST_CACHE.lock().unwrap();
        if let Some(cached) = cache.get(&key) {
            return Ok(cached.clone());
        }
    }

    let low = arc.to_string_lossy().to_lowercase();
    let mut entries = Vec::new();

    if is_zip_ext(&low) {
        if let Ok(file) = File::open(&arc) {
            if let Ok(mut zf) = ZipArchive::new(file) {
                for i in 0..zf.len() {
                    if let Ok(info) = zf.by_index_raw(i) {
                        let inner = norm_inner(info.name());
                        if inner.is_empty() {
                            continue;
                        }
                        let is_dir = info.is_dir();
                        entries.push(ArchiveEntry {
                            name: entry_basename(&inner),
                            inner_path: inner,
                            is_dir,
                            size: if is_dir { 0 } else { info.size() },
                            mtime: 0.0,
                        });
                    }
                }
            } else {
                entries = list_external(&arc)?;
            }
        }
    } else if is_tar_ext(&low) {
        let reader = open_tar_reader(&arc)?;
        let mut tf = TarArchive::new(reader);
        for entry_res in tf.entries().map_err(|e| ArchiveError::msg(e.to_string()))? {
            let entry = entry_res.map_err(|e| ArchiveError::msg(e.to_string()))?;
            let name_raw = entry
                .path()
                .map_err(|e| ArchiveError::msg(e.to_string()))?
                .to_string_lossy()
                .into_owned();
            let inner = norm_inner(&name_raw);
            if inner.is_empty() {
                continue;
            }
            let is_dir = entry.header().entry_type().is_dir();
            let mtime = entry.header().mtime().unwrap_or(0) as f64;
            let size = if is_dir { 0 } else { entry.size() };
            entries.push(ArchiveEntry {
                name: entry_basename(&inner),
                inner_path: inner,
                is_dir,
                size,
                mtime,
            });
        }
    } else {
        entries = list_external(&arc)?;
    }

    {
        let mut cache = LIST_CACHE.lock().unwrap();
        if cache.len() > 24 {
            cache.clear();
        }
        cache.insert(key, entries.clone());
    }
    Ok(entries)
}

fn list_external(arc: &Path) -> Result<Vec<ArchiveEntry>, ArchiveError> {
    let arc_str = arc.to_string_lossy().into_owned();
    let low = arc_str.to_lowercase();

    if (low.ends_with(".tar.zst") || low.ends_with(".tzst") || low.ends_with(".pkg.tar.zst"))
        && which("tar").is_some()
        && which("zstd").is_some()
    {
        if let Ok(out) = Command::new("tar")
            .args(["--zstd", "-tvf", &arc_str])
            .output()
        {
            if out.status.success() {
                return Ok(parse_tar_tvf(&String::from_utf8_lossy(&out.stdout)));
            }
        }
    }
    if which("7z").is_some() {
        if let Ok(out) = Command::new("7z").args(["l", "-slt", &arc_str]).output() {
            if out.status.success() {
                let parsed = parse_7z_slt(&String::from_utf8_lossy(&out.stdout));
                if !parsed.is_empty() {
                    return Ok(parsed);
                }
            }
        }
    }
    if which("bsdtar").is_some() {
        if let Ok(out) = Command::new("bsdtar").args(["-tvf", &arc_str]).output() {
            if out.status.success() {
                return Ok(parse_tar_tvf(&String::from_utf8_lossy(&out.stdout)));
            }
        }
    }
    if low.ends_with(".rar") && which("unrar").is_some() {
        if let Ok(out) = Command::new("unrar").args(["lb", &arc_str]).output() {
            if out.status.success() {
                let mut entries = Vec::new();
                for ln in String::from_utf8_lossy(&out.stdout).lines() {
                    let inner = norm_inner(ln);
                    if !inner.is_empty() {
                        entries.push(ArchiveEntry {
                            name: entry_basename(&inner),
                            inner_path: inner,
                            is_dir: ln.trim_end().ends_with('/'),
                            size: 0,
                            mtime: 0.0,
                        });
                    }
                }
                return Ok(entries);
            }
        }
    }

    let name = arc
        .file_name()
        .map(|s| s.to_string_lossy().into_owned())
        .unwrap_or_default();
    Err(ArchiveError::msg(format!(
        "Cannot browse {}: no compatible backend found",
        name
    )))
}

fn parse_7z_slt(output: &str) -> Vec<ArchiveEntry> {
    let mut entries = Vec::new();
    let mut cur: HashMap<String, String> = HashMap::new();
    let mut in_body = false;

    let push_cur = |cur: &HashMap<String, String>, entries: &mut Vec<ArchiveEntry>| {
        if let Some(p) = cur.get("Path") {
            let inner = norm_inner(p);
            if !inner.is_empty() {
                let is_dir = cur.get("Folder").is_some_and(|v| v == "+")
                    || cur.get("Attributes").is_some_and(|v| v.starts_with('D'));
                let size = cur
                    .get("Size")
                    .and_then(|s| s.parse::<u64>().ok())
                    .unwrap_or(0);
                entries.push(ArchiveEntry {
                    name: entry_basename(&inner),
                    inner_path: inner,
                    is_dir,
                    size: if is_dir { 0 } else { size },
                    mtime: 0.0,
                });
            }
        }
    };

    for raw in output.lines() {
        let line = raw.trim();
        if line == "----------" {
            in_body = true;
            cur.clear();
            continue;
        }
        if !in_body {
            continue;
        }
        if line.is_empty() {
            push_cur(&cur, &mut entries);
            cur.clear();
            continue;
        }
        if let Some((k, v)) = line.split_once(" = ") {
            cur.insert(k.trim().to_string(), v.trim().to_string());
        }
    }
    push_cur(&cur, &mut entries);
    entries
}

fn parse_tar_tvf(output: &str) -> Vec<ArchiveEntry> {
    let mut out = Vec::new();
    for line in output.lines() {
        let parts: Vec<&str> = line.split_whitespace().collect();
        if parts.len() >= 6 {
            let perms = parts[0];
            let is_dir = perms.starts_with('d');
            // Find size token (usually index 2 or 4 depending on tar/bsdtar)
            let size = parts
                .get(2)
                .and_then(|s| s.parse::<u64>().ok())
                .or_else(|| parts.get(4).and_then(|s| s.parse::<u64>().ok()))
                .unwrap_or(0);
            if let Some(date_idx) = parts
                .iter()
                .position(|p| p.len() == 10 && p.chars().nth(4) == Some('-'))
            {
                if date_idx + 2 < parts.len() {
                    let raw_rest = parts[date_idx + 2..].join(" ");
                    let raw_path = raw_rest.split(" -> ").next().unwrap_or("");
                    let inner = norm_inner(raw_path);
                    if !inner.is_empty() {
                        let dir_flag = is_dir || raw_path.ends_with('/');
                        out.push(ArchiveEntry {
                            name: entry_basename(&inner),
                            inner_path: inner,
                            is_dir: dir_flag,
                            size: if dir_flag { 0 } else { size },
                            mtime: 0.0,
                        });
                    }
                }
            }
        }
    }
    out
}

pub fn list_archive_dir(
    archive_path: &Path,
    inner_dir: &str,
) -> Result<Vec<ArchiveEntry>, ArchiveError> {
    let prefix = norm_inner(inner_dir);
    let entries = list_archive(archive_path)?;
    let mut by_name: HashMap<String, ArchiveEntry> = HashMap::new();

    for e in entries {
        let rel = if !prefix.is_empty() {
            let pfx = format!("{}/", prefix);
            let Some(r) = e.inner_path.strip_prefix(&pfx) else {
                continue;
            };
            r
        } else {
            e.inner_path.as_str()
        };
        if rel.is_empty() {
            continue;
        }
        if let Some((child_name, _)) = rel.split_once('/') {
            let child_inner = if prefix.is_empty() {
                child_name.to_string()
            } else {
                format!("{}/{}", prefix, child_name)
            };
            by_name.entry(child_name.to_string()).or_insert(ArchiveEntry {
                name: child_name.to_string(),
                inner_path: child_inner,
                is_dir: true,
                size: 0,
                mtime: e.mtime,
            });
        } else {
            let replace = match by_name.get(rel) {
                None => true,
                Some(prev) => (e.is_dir && !prev.is_dir) || (!e.is_dir && prev.size == 0),
            };
            if replace {
                by_name.insert(rel.to_string(), e);
            }
        }
    }

    let mut out: Vec<ArchiveEntry> = by_name.into_values().collect();
    out.sort_by(|a, b| (!a.is_dir).cmp(&(!b.is_dir)).then_with(|| a.name.to_lowercase().cmp(&b.name.to_lowercase())));
    Ok(out)
}

pub fn read_archive_member(
    archive_path: &Path,
    inner_path: &str,
    max_bytes: usize,
) -> Result<Vec<u8>, ArchiveError> {
    let arc = if archive_path.is_absolute() {
        archive_path.to_path_buf()
    } else {
        std::env::current_dir()
            .unwrap_or_default()
            .join(archive_path)
    };
    let inner = norm_inner(inner_path);
    if inner.is_empty() {
        return Ok(Vec::new());
    }
    let low = arc.to_string_lossy().to_lowercase();

    if is_zip_ext(&low) {
        if let Ok(file) = File::open(&arc) {
            if let Ok(mut zf) = ZipArchive::new(file) {
                for cand in [&inner, inner_path] {
                    if let Ok(entry) = zf.by_name(cand) {
                        let mut buf = Vec::new();
                        entry
                            .take(max_bytes as u64)
                            .read_to_end(&mut buf)
                            .map_err(|e| ArchiveError::msg(e.to_string()))?;
                        return Ok(buf);
                    }
                }
            }
        }
    } else if is_tar_ext(&low) {
        let reader = open_tar_reader(&arc)?;
        let mut tf = TarArchive::new(reader);
        for entry_res in tf.entries().map_err(|e| ArchiveError::msg(e.to_string()))? {
            let entry = entry_res.map_err(|e| ArchiveError::msg(e.to_string()))?;
            let path_str = entry
                .path()
                .map_err(|e| ArchiveError::msg(e.to_string()))?
                .to_string_lossy()
                .into_owned();
            if norm_inner(&path_str) == inner && entry.header().entry_type().is_file() {
                let mut buf = Vec::new();
                entry
                    .take(max_bytes as u64)
                    .read_to_end(&mut buf)
                    .map_err(|e| ArchiveError::msg(e.to_string()))?;
                return Ok(buf);
            }
        }
    }

    if let Some(tmp_path) = extract_member_temp(&arc, &inner)? {
        if tmp_path.is_file() {
            let f = File::open(tmp_path).map_err(|e| ArchiveError::msg(e.to_string()))?;
            let mut buf = Vec::new();
            f.take(max_bytes as u64)
                .read_to_end(&mut buf)
                .map_err(|e| ArchiveError::msg(e.to_string()))?;
            return Ok(buf);
        }
    }
    Ok(Vec::new())
}

pub fn extract_member(
    archive_path: &Path,
    inner_path: &str,
    dest_dir: &Path,
) -> Result<PathBuf, ArchiveError> {
    let arc = if archive_path.is_absolute() {
        archive_path.to_path_buf()
    } else {
        std::env::current_dir()
            .unwrap_or_default()
            .join(archive_path)
    };
    let inner = norm_inner(inner_path);
    if inner.is_empty() {
        return Err(ArchiveError::msg("Empty archive member path"));
    }
    fs::create_dir_all(dest_dir).map_err(|e| ArchiveError::msg(e.to_string()))?;
    let name = entry_basename(&inner);
    let target_name = unique_name(dest_dir, &name);
    let final_path = dest_dir.join(&target_name);
    let low = arc.to_string_lossy().to_lowercase();
    let prefix = format!("{}/", inner);

    if is_zip_ext(&low) {
        if let Ok(file) = File::open(&arc) {
            if let Ok(mut zf) = ZipArchive::new(file) {
                let mut indices = Vec::new();
                for i in 0..zf.len() {
                    if let Ok(info) = zf.by_index_raw(i) {
                        let n = norm_inner(info.name());
                        if n == inner || n.starts_with(&prefix) {
                            indices.push(i);
                        }
                    }
                }
                if indices.is_empty() {
                    return Err(ArchiveError::msg(format!("{} not found in archive", inner)));
                }
                if indices.len() == 1 {
                    let mut entry = zf
                        .by_index(indices[0])
                        .map_err(|e| ArchiveError::msg(e.to_string()))?;
                    if !entry.is_dir() {
                        safe_target(dest_dir, &target_name)?;
                        let mut fout = File::create(&final_path)
                            .map_err(|e| ArchiveError::msg(e.to_string()))?;
                        io::copy(&mut entry, &mut fout)
                            .map_err(|e| ArchiveError::msg(e.to_string()))?;
                        return Ok(final_path);
                    }
                }
                let tmp = TempDir::with_prefix("aether-arc-")
                    .map_err(|e| ArchiveError::msg(e.to_string()))?;
                for idx in indices {
                    let mut entry = zf
                        .by_index(idx)
                        .map_err(|e| ArchiveError::msg(e.to_string()))?;
                    let target = safe_target(tmp.path(), entry.name())?;
                    if entry.is_dir() {
                        fs::create_dir_all(&target).map_err(|e| ArchiveError::msg(e.to_string()))?;
                    } else {
                        if let Some(p) = target.parent() {
                            fs::create_dir_all(p).map_err(|e| ArchiveError::msg(e.to_string()))?;
                        }
                        let mut fout =
                            File::create(&target).map_err(|e| ArchiveError::msg(e.to_string()))?;
                        io::copy(&mut entry, &mut fout)
                            .map_err(|e| ArchiveError::msg(e.to_string()))?;
                    }
                }
                let extracted = tmp.path().join(&inner);
                if !extracted.exists() {
                    return Err(ArchiveError::msg(format!(
                        "{} could not be extracted",
                        inner
                    )));
                }
                fs::rename(&extracted, &final_path)
                    .map_err(|e| ArchiveError::msg(e.to_string()))?;
                return Ok(final_path);
            }
        }
    } else if is_tar_ext(&low) {
        let reader = open_tar_reader(&arc)?;
        let mut tf = TarArchive::new(reader);
        let tmp = TempDir::with_prefix("aether-arc-")
            .map_err(|e| ArchiveError::msg(e.to_string()))?;
        let mut found = false;
        for entry_res in tf.entries().map_err(|e| ArchiveError::msg(e.to_string()))? {
            let mut entry = entry_res.map_err(|e| ArchiveError::msg(e.to_string()))?;
            let path_str = entry
                .path()
                .map_err(|e| ArchiveError::msg(e.to_string()))?
                .to_string_lossy()
                .into_owned();
            let n = norm_inner(&path_str);
            if n == inner || n.starts_with(&prefix) {
                found = true;
                let target = safe_target(tmp.path(), &path_str)?;
                entry
                    .unpack(&target)
                    .map_err(|e| ArchiveError::msg(e.to_string()))?;
            }
        }
        if !found {
            return Err(ArchiveError::msg(format!("{} not found in archive", inner)));
        }
        let extracted = tmp.path().join(&inner);
        if !extracted.exists() {
            return Err(ArchiveError::msg(format!(
                "{} could not be extracted",
                inner
            )));
        }
        fs::rename(&extracted, &final_path).map_err(|e| ArchiveError::msg(e.to_string()))?;
        return Ok(final_path);
    }

    let tmp = TempDir::with_prefix("aether-arc-").map_err(|e| ArchiveError::msg(e.to_string()))?;
    extract_external_member(&arc, &inner, tmp.path())?;
    let mut extracted = tmp.path().join(&inner);
    if !extracted.exists() {
        let cand = tmp.path().join(&name);
        if cand.exists() {
            extracted = cand;
        }
    }
    if !extracted.exists() {
        return Err(ArchiveError::msg(format!(
            "{} could not be extracted",
            inner
        )));
    }
    fs::rename(&extracted, &final_path).map_err(|e| ArchiveError::msg(e.to_string()))?;
    Ok(final_path)
}

fn extract_external_member(
    arc: &Path,
    inner: &str,
    out_dir: &Path,
) -> Result<(), ArchiveError> {
    let arc_str = arc.to_string_lossy().into_owned();
    let out_str = out_dir.to_string_lossy().into_owned();
    let low = arc_str.to_lowercase();

    if (low.ends_with(".tar.zst") || low.ends_with(".tzst") || low.ends_with(".pkg.tar.zst"))
        && which("tar").is_some()
        && which("zstd").is_some()
    {
        if let Ok(out) = Command::new("tar")
            .args(["--zstd", "-xf", &arc_str, "-C", &out_str, inner])
            .output()
        {
            if out.status.success() {
                return Ok(());
            }
        }
    }
    if which("7z").is_some() {
        if let Ok(out) = Command::new("7z")
            .args(["x", "-y", &format!("-o{}", out_str), &arc_str, inner])
            .output()
        {
            if out.status.success() {
                return Ok(());
            }
        }
    }
    if which("bsdtar").is_some() {
        if let Ok(out) = Command::new("bsdtar")
            .args(["-xf", &arc_str, "-C", &out_str, inner])
            .output()
        {
            if out.status.success() {
                return Ok(());
            }
        }
    }
    Err(ArchiveError::msg("Could not extract member from archive"))
}

pub fn extract_member_temp(
    archive_path: &Path,
    inner_path: &str,
) -> Result<Option<PathBuf>, ArchiveError> {
    let arc = if archive_path.is_absolute() {
        archive_path.to_path_buf()
    } else {
        std::env::current_dir()
            .unwrap_or_default()
            .join(archive_path)
    };
    let inner = norm_inner(inner_path);
    if inner.is_empty() {
        return Ok(None);
    }
    let mut hasher = Sha1::new();
    if let Ok(st) = fs::metadata(&arc) {
        let mtime_ns = st.mtime() * 1_000_000_000 + st.mtime_nsec();
        hasher.update(format!("{}\0{}\0{}", arc.display(), mtime_ns, inner).as_bytes());
    } else {
        hasher.update(format!("{}\0{}", arc.display(), inner).as_bytes());
    }
    let digest = hasher.finalize();
    let hex: String = digest.iter().take(8).map(|b| format!("{:02x}", b)).collect();

    let cache_home = std::env::var("XDG_CACHE_HOME")
        .ok()
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| {
            let home = std::env::var("HOME").unwrap_or_else(|_| "/".to_string());
            format!("{}/.cache", home.trim_end_matches('/'))
        });
    let base_cache = PathBuf::from(cache_home)
        .join("aether")
        .join("archive-peek")
        .join(hex);
    let out_file = base_cache.join(entry_basename(&inner));
    if out_file.exists() {
        return Ok(Some(out_file));
    }
    fs::create_dir_all(&base_cache).map_err(|e| ArchiveError::msg(e.to_string()))?;
    extract_member(&arc, &inner, &base_cache).map(Some)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_archive_helpers_and_zip_roundtrip() {
        assert!(is_archive("foo.tar.gz"));
        assert!(!is_archive("foo.txt"));
        assert_eq!(archive_stem("/tmp/my.pkg.tar.zst"), "my");
        assert_eq!(
            parse_archive_uri("archive:///tmp/a.zip#dir/file.txt"),
            Some((PathBuf::from("/tmp/a.zip"), "dir/file.txt".to_string()))
        );

        let tmp = tempfile::tempdir().unwrap();
        let src = tmp.path().join("hello.txt");
        fs::write(&src, "archive content").unwrap();
        let arc = tmp.path().join("test.zip");
        compress(&[src], &arc, None).unwrap();

        let entries = list_archive_dir(&arc, "").unwrap();
        assert_eq!(entries.len(), 1);
        assert_eq!(entries[0].name, "hello.txt");

        let bytes = read_archive_member(&arc, "hello.txt", 1024).unwrap();
        assert_eq!(bytes, b"archive content");

        let out_dir = tmp.path().join("out");
        let extracted = extract(&arc, &out_dir, None, true).unwrap();
        assert_eq!(
            fs::read_to_string(extracted.join("hello.txt")).unwrap(),
            "archive content"
        );
    }

    #[test]
    fn test_safe_target_blocks_traversal() {
        let tmp = tempfile::tempdir().unwrap();
        assert!(safe_target(tmp.path(), "../etc/passwd").is_err());
        assert!(safe_target(tmp.path(), "/etc/passwd").is_err());
        assert!(safe_target(tmp.path(), "sub/file.txt").is_ok());
    }
}
