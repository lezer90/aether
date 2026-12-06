//! Filesystem-agnostic time-travel snapshots and cross-reboot SQLite undo stack.

use crate::fileops::UndoRecord;
use crate::trash::TrashRecord;
use flate2::read::GzDecoder;
use flate2::write::GzEncoder;
use rusqlite::{params, Connection};
use serde::{Deserialize, Serialize};
use sha1::{Digest, Sha1};
use std::collections::{HashMap, HashSet};
use std::fs::{self, File};
use std::os::unix::fs::MetadataExt;
use std::path::{Component, Path, PathBuf};
use std::process::Command;
use std::sync::Mutex;
use std::time::{SystemTime, UNIX_EPOCH};
use tar::{Archive as TarArchive, Builder as TarBuilder};

pub const SKIP_SNAPSHOT_DIRS: &[&str] = &[
    ".git",
    "node_modules",
    "__pycache__",
    "venv",
    ".venv",
    ".cache",
    "target",
];

fn data_dir() -> PathBuf {
    let base = std::env::var("XDG_DATA_HOME")
        .ok()
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| {
            let home = std::env::var("HOME").unwrap_or_else(|_| "/".to_string());
            format!("{}/.local/share", home.trim_end_matches('/'))
        });
    let d = PathBuf::from(base).join("aether");
    let _ = fs::create_dir_all(&d);
    d
}

pub fn history_root() -> PathBuf {
    let d = data_dir().join("history");
    let _ = fs::create_dir_all(&d);
    d
}

pub fn undo_db_path() -> PathBuf {
    data_dir().join("undo.db")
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

fn now_secs() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

fn format_timestamp(ts: f64) -> String {
    unsafe {
        let secs = ts as libc::time_t;
        let mut tm: libc::tm = std::mem::zeroed();
        libc::localtime_r(&secs, &mut tm);
        format!(
            "{:04}-{:02}-{:02} {:02}:{:02}:{:02}",
            tm.tm_year + 1900,
            tm.tm_mon + 1,
            tm.tm_mday,
            tm.tm_hour,
            tm.tm_min,
            tm.tm_sec
        )
    }
}

// =========================================================================== filesystem detection

/// Detect underlying filesystem type (e.g. `'btrfs'`, `'zfs'`, `'ext4'`, `'xfs'`, `'tmpfs'`).
pub fn detect_filesystem(path: &Path) -> String {
    let target = fs::canonicalize(path)
        .unwrap_or_else(|_| path.to_path_buf())
        .display()
        .to_string();
    let mut best_mp = String::new();
    let mut best_fs = String::new();

    if let Ok(content) = fs::read_to_string("/proc/mounts") {
        for line in content.lines() {
            let parts: Vec<&str> = line.split_whitespace().collect();
            if parts.len() < 3 {
                continue;
            }
            let mp = parts[1].replace("\\040", " ");
            let fstype = parts[2].to_lowercase();
            let mp_prefix = if mp == "/" {
                "/".to_string()
            } else {
                format!("{}/", mp.trim_end_matches('/'))
            };
            if (target == mp || target.starts_with(&mp_prefix)) && mp.len() >= best_mp.len() {
                best_mp = mp;
                best_fs = fstype;
            }
        }
    }
    if !best_fs.is_empty() {
        return best_fs;
    }
    if let Ok(out) = Command::new("stat")
        .args(["-f", "-c", "%T", &target])
        .output()
    {
        if out.status.success() {
            let s = String::from_utf8_lossy(&out.stdout).trim().to_lowercase();
            if !s.is_empty() {
                return s;
            }
        }
    }
    "unknown".to_string()
}

// =========================================================================== time-travel snapshots

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Snapshot {
    pub id: String,
    pub dir_path: String,
    pub timestamp: f64,
    pub fs_type: String,
    /// `btrfs | zfs | shadow`
    pub backend: String,
    pub storage_path: String,
    pub size_bytes: u64,
    pub file_count: usize,
    pub label: String,
    /// `rel -> (size, mtime)`
    pub manifest: HashMap<String, (u64, f64)>,
}

impl Snapshot {
    pub fn time_label(&self) -> String {
        format_timestamp(self.timestamp)
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SnapshotDiff {
    pub added: Vec<String>,
    pub removed: Vec<String>,
    pub modified: Vec<String>,
}

pub struct TimeTravelStore {
    pub max_bytes: u64,
    pub max_snapshots: usize,
    root_override: Option<PathBuf>,
    lock: Mutex<()>,
}

impl TimeTravelStore {
    pub fn new(max_mb: u64, max_snapshots: usize) -> Self {
        Self {
            max_bytes: max_mb.max(32) * 1024 * 1024,
            max_snapshots: max_snapshots.max(1),
            root_override: None,
            lock: Mutex::new(()),
        }
    }

    pub fn with_root(root: PathBuf, max_mb: u64, max_snapshots: usize) -> Self {
        let _ = fs::create_dir_all(&root);
        Self {
            max_bytes: max_mb.max(32) * 1024 * 1024,
            max_snapshots: max_snapshots.max(1),
            root_override: Some(root),
            lock: Mutex::new(()),
        }
    }

    fn root_dir(&self) -> PathBuf {
        self.root_override.clone().unwrap_or_else(history_root)
    }

    fn dir_bucket(&self, dir_path: &Path) -> PathBuf {
        let real = fs::canonicalize(dir_path).unwrap_or_else(|_| dir_path.to_path_buf());
        let mut hasher = Sha1::new();
        hasher.update(real.to_string_lossy().as_bytes());
        let digest = hasher.finalize();
        let hex: String = digest.iter().take(8).map(|b| format!("{:02x}", b)).collect();
        let d = self.root_dir().join(hex);
        let _ = fs::create_dir_all(&d);
        d
    }

    fn meta_file(bucket: &Path) -> PathBuf {
        bucket.join("snapshots.json")
    }

    fn load_meta(bucket: &Path) -> Vec<Snapshot> {
        let p = Self::meta_file(bucket);
        fs::read_to_string(&p)
            .ok()
            .and_then(|s| serde_json::from_str::<Vec<Snapshot>>(&s).ok())
            .unwrap_or_default()
    }

    fn save_meta(bucket: &Path, rows: &[Snapshot]) -> std::io::Result<()> {
        let p = Self::meta_file(bucket);
        let tmp = PathBuf::from(format!("{}.tmp", p.display()));
        let json = serde_json::to_string_pretty(rows).map_err(std::io::Error::other)?;
        fs::write(&tmp, json)?;
        fs::rename(&tmp, &p)?;
        Ok(())
    }

    fn scan_manifest(dir_path: &Path) -> HashMap<String, (u64, f64)> {
        let mut manifest = HashMap::new();
        let root = if dir_path.is_absolute() {
            dir_path.to_path_buf()
        } else {
            std::env::current_dir().unwrap_or_default().join(dir_path)
        };
        let mut stack = vec![root.clone()];
        while let Some(cur) = stack.pop() {
            let Ok(entries) = fs::read_dir(&cur) else {
                continue;
            };
            for entry in entries.flatten() {
                let p = entry.path();
                let fname = entry.file_name().to_string_lossy().into_owned();
                if p.is_dir() {
                    if !SKIP_SNAPSHOT_DIRS.contains(&fname.as_str()) {
                        stack.push(p);
                    }
                    continue;
                }
                if let Ok(rel) = p.strip_prefix(&root) {
                    if let Ok(st) = fs::symlink_metadata(&p) {
                        let mtime = (st.mtime() as f64) + (st.mtime_nsec() as f64 / 1e9);
                        let rounded = (mtime * 1000.0).round() / 1000.0;
                        manifest.insert(
                            rel.to_string_lossy().replace('\\', "/"),
                            (st.len(), rounded),
                        );
                    }
                }
            }
        }
        manifest
    }

    pub fn create_snapshot(&self, dir_path: &Path, label: &str) -> std::io::Result<Snapshot> {
        let abs = if dir_path.is_absolute() {
            dir_path.to_path_buf()
        } else {
            std::env::current_dir()?.join(dir_path)
        };
        if !abs.is_dir() {
            return Err(std::io::Error::new(
                std::io::ErrorKind::NotFound,
                format!("Not a directory: {}", abs.display()),
            ));
        }

        let _guard = self.lock.lock().unwrap();
        let fs_type = detect_filesystem(&abs);
        let ts = now_secs();
        let snap_id = format!("{}", (ts * 1000.0) as u128);
        let bucket = self.dir_bucket(&abs);
        let manifest = Self::scan_manifest(&abs);

        let mut backend = "shadow".to_string();
        let mut storage_path = String::new();
        let mut size_bytes = 0u64;

        if fs_type == "btrfs" && which("btrfs").is_some() {
            let btrfs_target = bucket.join(format!("btrfs-{}", snap_id));
            if let Ok(out) = Command::new("btrfs")
                .args([
                    "subvolume",
                    "snapshot",
                    "-r",
                    &abs.to_string_lossy(),
                    &btrfs_target.to_string_lossy(),
                ])
                .output()
            {
                if out.status.success() && btrfs_target.is_dir() {
                    backend = "btrfs".to_string();
                    storage_path = btrfs_target.display().to_string();
                }
            }
        }

        if backend == "shadow" && fs_type == "zfs" && which("zfs").is_some() {
            if let Some(ds) = Self::zfs_dataset_for(&abs) {
                let zfs_name = format!("{}@aether-{}", ds, snap_id);
                if let Ok(out) = Command::new("zfs").args(["snapshot", &zfs_name]).output() {
                    if out.status.success() {
                        backend = "zfs".to_string();
                        storage_path = zfs_name;
                    }
                }
            }
        }

        if backend == "shadow" {
            let sp = Self::write_shadow_archive(&abs, &bucket, &snap_id)?;
            size_bytes = fs::metadata(&sp).map(|m| m.len()).unwrap_or(0);
            storage_path = sp.display().to_string();
        }

        let snap = Snapshot {
            id: snap_id,
            dir_path: abs.display().to_string(),
            timestamp: ts,
            fs_type,
            backend: backend.clone(),
            storage_path,
            size_bytes,
            file_count: manifest.len(),
            label: if label.is_empty() {
                format!("Snapshot ({})", backend)
            } else {
                label.to_string()
            },
            manifest,
        };

        let mut rows = Self::load_meta(&bucket);
        rows.push(snap.clone());
        Self::save_meta(&bucket, &rows)?;
        self.enforce_retention();
        Ok(snap)
    }

    fn zfs_dataset_for(dir_path: &Path) -> Option<String> {
        let out = Command::new("zfs")
            .args(["list", "-H", "-o", "name,mountpoint"])
            .output()
            .ok()?;
        if !out.status.success() {
            return None;
        }
        let real = fs::canonicalize(dir_path)
            .unwrap_or_else(|_| dir_path.to_path_buf())
            .display()
            .to_string();
        let mut best_mp = String::new();
        let mut best_ds = String::new();
        for line in String::from_utf8_lossy(&out.stdout).lines() {
            if let Some((ds, mp)) = line.split_once('\t') {
                let mp_prefix = if mp == "/" {
                    "/".to_string()
                } else {
                    format!("{}/", mp.trim_end_matches('/'))
                };
                if (real == mp || real.starts_with(&mp_prefix)) && mp.len() >= best_mp.len() {
                    best_mp = mp.to_string();
                    best_ds = ds.to_string();
                }
            }
        }
        (best_mp == real).then_some(best_ds)
    }

    fn write_shadow_archive(
        dir_path: &Path,
        bucket: &Path,
        snap_id: &str,
    ) -> std::io::Result<PathBuf> {
        if which("tar").is_some() && which("zstd").is_some() {
            let out = bucket.join(format!("{}.tar.zst", snap_id));
            let mut cmd = Command::new("tar");
            cmd.arg("--zstd");
            for d in SKIP_SNAPSHOT_DIRS {
                cmd.arg(format!("--exclude={}", d));
            }
            cmd.args([
                "-cf",
                &out.to_string_lossy(),
                "-C",
                &dir_path.to_string_lossy(),
                ".",
            ]);
            if let Ok(res) = cmd.output() {
                if res.status.success() && out.exists() {
                    return Ok(out);
                }
            }
        }

        let out = bucket.join(format!("{}.tar.gz", snap_id));
        let fout = File::create(&out)?;
        let enc = GzEncoder::new(fout, flate2::Compression::default());
        let mut tb = TarBuilder::new(enc);
        let mut stack = vec![dir_path.to_path_buf()];
        while let Some(cur) = stack.pop() {
            let Ok(entries) = fs::read_dir(&cur) else {
                continue;
            };
            for entry in entries.flatten() {
                let p = entry.path();
                let fname = entry.file_name().to_string_lossy().into_owned();
                if p.is_dir() {
                    if !SKIP_SNAPSHOT_DIRS.contains(&fname.as_str()) {
                        stack.push(p);
                    }
                    continue;
                }
                if let Ok(rel) = p.strip_prefix(dir_path) {
                    let _ = tb.append_path_with_name(&p, rel);
                }
            }
        }
        let enc = tb.into_inner()?;
        drop(enc);
        Ok(out)
    }

    pub fn list_snapshots(&self, dir_path: &Path) -> Vec<Snapshot> {
        let bucket = self.dir_bucket(dir_path);
        let mut out: Vec<Snapshot> = Self::load_meta(&bucket)
            .into_iter()
            .filter(|s| {
                let sp = Path::new(&s.storage_path);
                match s.backend.as_str() {
                    "shadow" => sp.exists(),
                    "btrfs" => sp.is_dir(),
                    _ => true,
                }
            })
            .collect();
        out.sort_by(|a, b| {
            a.timestamp
                .partial_cmp(&b.timestamp)
                .unwrap_or(std::cmp::Ordering::Equal)
        });
        out
    }

    pub fn diff_snapshot(&self, snap: &Snapshot, dir_path: Option<&Path>) -> SnapshotDiff {
        let target = dir_path.unwrap_or_else(|| Path::new(&snap.dir_path));
        let current = Self::scan_manifest(target);
        let snap_keys: HashSet<&String> = snap.manifest.keys().collect();
        let cur_keys: HashSet<&String> = current.keys().collect();

        let mut added: Vec<String> = cur_keys.difference(&snap_keys).map(|s| (*s).clone()).collect();
        let mut removed: Vec<String> = snap_keys.difference(&cur_keys).map(|s| (*s).clone()).collect();
        let mut modified: Vec<String> = snap_keys
            .intersection(&cur_keys)
            .filter(|k| {
                let s = snap.manifest[**k];
                let c = current[**k];
                s.0 != c.0 || (s.1 - c.1).abs() > 1.0
            })
            .map(|s| (*s).clone())
            .collect();

        added.sort();
        removed.sort();
        modified.sort();
        SnapshotDiff {
            added,
            removed,
            modified,
        }
    }

    pub fn restore_snapshot(
        &self,
        snap: &Snapshot,
        target_dir: Option<&Path>,
    ) -> std::io::Result<usize> {
        let dest_raw = target_dir.unwrap_or_else(|| Path::new(&snap.dir_path));
        let dest = if dest_raw.is_absolute() {
            dest_raw.to_path_buf()
        } else {
            std::env::current_dir()?.join(dest_raw)
        };
        fs::create_dir_all(&dest)?;

        if snap.backend == "btrfs" && Path::new(&snap.storage_path).is_dir() {
            return copy_tree_filtered(Path::new(&snap.storage_path), &dest);
        }
        if snap.backend == "zfs" && which("zfs").is_some() {
            let snap_short = snap.storage_path.split('@').nth(1).unwrap_or("");
            let zfs_dir = dest.join(".zfs").join("snapshot").join(snap_short);
            if zfs_dir.is_dir() {
                return copy_tree_filtered(&zfs_dir, &dest);
            }
        }

        if snap.storage_path.ends_with(".tar.zst") && which("tar").is_some() && which("zstd").is_some() {
            let out = Command::new("tar")
                .args([
                    "--zstd",
                    "-xf",
                    &snap.storage_path,
                    "-C",
                    &dest.to_string_lossy(),
                ])
                .output()?;
            if !out.status.success() {
                let err = String::from_utf8_lossy(&out.stderr).trim().to_string();
                return Err(std::io::Error::other(if err.is_empty() {
                    "Failed to restore tar.zst snapshot".to_string()
                } else {
                    err
                }));
            }
            return Ok(snap.file_count);
        }

        let file = File::open(&snap.storage_path)?;
        let reader: Box<dyn std::io::Read> = if snap.storage_path.ends_with(".gz") {
            Box::new(GzDecoder::new(file))
        } else {
            Box::new(file)
        };
        let mut tf = TarArchive::new(reader);
        let mut restored = 0usize;
        for entry_res in tf.entries()? {
            let mut entry = entry_res?;
            let path = entry.path()?.into_owned();
            if path.is_absolute()
                || path.components().any(|c| matches!(c, Component::ParentDir))
            {
                continue;
            }
            let target = dest.join(&path);
            if entry.header().entry_type().is_file() {
                if let Some(p) = target.parent() {
                    fs::create_dir_all(p)?;
                }
                entry.unpack(&target)?;
                restored += 1;
            } else {
                entry.unpack(&target)?;
            }
        }
        Ok(restored)
    }

    fn enforce_retention(&self) {
        let root = self.root_dir();
        let Ok(buckets) = fs::read_dir(&root) else {
            return;
        };
        let mut total_bytes = 0u64;
        let mut changed_buckets: HashMap<PathBuf, Vec<Snapshot>> = HashMap::new();

        for entry in buckets.flatten() {
            let bucket = entry.path();
            if !bucket.is_dir() {
                continue;
            }
            let mut rows = Self::load_meta(&bucket);
            rows.sort_by(|a, b| {
                a.timestamp
                    .partial_cmp(&b.timestamp)
                    .unwrap_or(std::cmp::Ordering::Equal)
            });
            for r in &rows {
                total_bytes += r.size_bytes;
            }
            let mut modified = false;
            while rows.len() > self.max_snapshots {
                let old = rows.remove(0);
                Self::delete_storage(&old);
                total_bytes = total_bytes.saturating_sub(old.size_bytes);
                modified = true;
            }
            if modified {
                changed_buckets.insert(bucket, rows);
            }
        }

        if total_bytes > self.max_bytes {
            if let Ok(buckets2) = fs::read_dir(&root) {
                for entry in buckets2.flatten() {
                    let bucket = entry.path();
                    if bucket.is_dir() && !changed_buckets.contains_key(&bucket) {
                        changed_buckets.insert(bucket.clone(), Self::load_meta(&bucket));
                    }
                }
            }
            let mut flat: Vec<(f64, PathBuf, String)> = Vec::new();
            for (b, rows) in &changed_buckets {
                for r in rows {
                    flat.push((r.timestamp, b.clone(), r.id.clone()));
                }
            }
            flat.sort_by(|a, b| a.0.partial_cmp(&b.0).unwrap_or(std::cmp::Ordering::Equal));
            for (_ts, bucket, id) in flat {
                if total_bytes <= self.max_bytes {
                    break;
                }
                if let Some(rows) = changed_buckets.get_mut(&bucket) {
                    if let Some(pos) = rows.iter().position(|r| r.id == id) {
                        let old = rows.remove(pos);
                        Self::delete_storage(&old);
                        total_bytes = total_bytes.saturating_sub(old.size_bytes);
                    }
                }
            }
        }

        for (bucket, rows) in changed_buckets {
            let _ = Self::save_meta(&bucket, &rows);
        }
    }

    fn delete_storage(row: &Snapshot) {
        if row.storage_path.is_empty() {
            return;
        }
        let sp = Path::new(&row.storage_path);
        if row.backend == "btrfs" && sp.is_dir() && which("btrfs").is_some() {
            let _ = Command::new("btrfs")
                .args(["subvolume", "delete", &row.storage_path])
                .output();
        } else if row.backend == "shadow" && sp.exists() {
            let _ = fs::remove_file(sp);
        }
    }
}

fn copy_tree_filtered(src_root: &Path, dest: &Path) -> std::io::Result<usize> {
    let mut restored = 0usize;
    let mut stack = vec![src_root.to_path_buf()];
    while let Some(cur) = stack.pop() {
        let Ok(entries) = fs::read_dir(&cur) else {
            continue;
        };
        for entry in entries.flatten() {
            let p = entry.path();
            let fname = entry.file_name().to_string_lossy().into_owned();
            if p.is_dir() {
                if !SKIP_SNAPSHOT_DIRS.contains(&fname.as_str()) {
                    stack.push(p);
                }
                continue;
            }
            if let Ok(rel) = p.strip_prefix(src_root) {
                let dst_file = dest.join(rel);
                if let Some(parent) = dst_file.parent() {
                    fs::create_dir_all(parent)?;
                }
                fs::copy(&p, &dst_file)?;
                restored += 1;
            }
        }
    }
    Ok(restored)
}

// =========================================================================== persistent SQLite undo stack

#[derive(Debug, Clone)]
pub struct UndoEntry {
    pub id: i64,
    pub timestamp: f64,
    pub label: String,
    pub kind: String,
    pub record: UndoRecord,
    pub diff_preview: String,
}

#[derive(Serialize, Deserialize)]
struct TrashRecSer {
    trashed: String,
    info: String,
    original: String,
}

#[derive(Serialize, Deserialize)]
struct UndoPayloadSer {
    label: String,
    kind: String,
    pairs: Vec<(String, String)>,
    created: Vec<String>,
    trash_records: Vec<TrashRecSer>,
}

fn build_diff_preview(rec: &UndoRecord) -> String {
    let mut lines = vec![format!("Operation: {} ({})", rec.label, rec.kind)];
    for (before, after) in rec.pairs.iter().take(25) {
        lines.push(format!("  {}  -->  {}", after, before));
    }
    if rec.pairs.len() > 25 {
        lines.push(format!(
            "  ... and {} more moved/renamed items",
            rec.pairs.len() - 25
        ));
    }
    for tr in rec.trash_records.iter().take(25) {
        lines.push(format!("  Restore from trash: {}", tr.original));
    }
    if rec.trash_records.len() > 25 {
        lines.push(format!(
            "  ... and {} more trashed items",
            rec.trash_records.len() - 25
        ));
    }
    for path in rec.created.iter().take(25) {
        lines.push(format!("  Move created item to Trash: {}", path));
    }
    if rec.created.len() > 25 {
        lines.push(format!(
            "  ... and {} more created items",
            rec.created.len() - 25
        ));
    }
    lines.join("\n")
}

pub struct PersistentUndoDB {
    pub db_path: PathBuf,
    pub max_entries: usize,
    lock: Mutex<()>,
}

impl PersistentUndoDB {
    pub fn new(db_path: Option<&Path>, max_entries: usize) -> rusqlite::Result<Self> {
        let path = db_path.map(Path::to_path_buf).unwrap_or_else(undo_db_path);
        if let Some(parent) = path.parent() {
            let _ = fs::create_dir_all(parent);
        }
        let db = Self {
            db_path: path,
            max_entries,
            lock: Mutex::new(()),
        };
        db.init_schema()?;
        Ok(db)
    }

    fn connect(&self) -> rusqlite::Result<Connection> {
        Connection::open(&self.db_path)
    }

    fn init_schema(&self) -> rusqlite::Result<()> {
        let _guard = self.lock.lock().unwrap();
        let conn = self.connect()?;
        conn.execute(
            "CREATE TABLE IF NOT EXISTS undo_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp REAL NOT NULL,
                label TEXT NOT NULL,
                kind TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                diff_preview TEXT NOT NULL,
                undone INTEGER NOT NULL DEFAULT 0
            )",
            [],
        )?;
        Ok(())
    }

    pub fn push(&self, rec: &UndoRecord) -> rusqlite::Result<i64> {
        let payload = UndoPayloadSer {
            label: rec.label.clone(),
            kind: rec.kind.clone(),
            pairs: rec.pairs.clone(),
            created: rec.created.clone(),
            trash_records: rec
                .trash_records
                .iter()
                .map(|tr| TrashRecSer {
                    trashed: tr.trashed.clone(),
                    info: tr.info.clone(),
                    original: tr.original.clone(),
                })
                .collect(),
        };
        let payload_json = serde_json::to_string(&payload).unwrap_or_default();
        let diff_preview = build_diff_preview(rec);

        let _guard = self.lock.lock().unwrap();
        let conn = self.connect()?;
        conn.execute(
            "INSERT INTO undo_log (timestamp, label, kind, payload_json, diff_preview, undone)
             VALUES (?1, ?2, ?3, ?4, ?5, 0)",
            params![now_secs(), rec.label, rec.kind, payload_json, diff_preview],
        )?;
        let row_id = conn.last_insert_rowid();
        conn.execute(
            "DELETE FROM undo_log WHERE id NOT IN (SELECT id FROM undo_log ORDER BY id DESC LIMIT ?1)",
            params![self.max_entries as i64],
        )?;
        Ok(row_id)
    }

    fn decode_row(
        id: i64,
        ts: f64,
        label: String,
        kind: String,
        payload_json: String,
        diff_preview: String,
    ) -> UndoEntry {
        let data: UndoPayloadSer = serde_json::from_str(&payload_json).unwrap_or(UndoPayloadSer {
            label: label.clone(),
            kind: kind.clone(),
            pairs: Vec::new(),
            created: Vec::new(),
            trash_records: Vec::new(),
        });
        let rec = UndoRecord {
            label: data.label,
            kind: data.kind,
            pairs: data.pairs,
            trash_records: data
                .trash_records
                .into_iter()
                .map(|t| TrashRecord {
                    trashed: t.trashed,
                    info: t.info,
                    original: t.original,
                })
                .collect(),
            created: data.created,
        };
        UndoEntry {
            id,
            timestamp: ts,
            label,
            kind,
            record: rec,
            diff_preview,
        }
    }

    pub fn peek_latest(&self) -> rusqlite::Result<Option<UndoEntry>> {
        let _guard = self.lock.lock().unwrap();
        let conn = self.connect()?;
        let mut stmt = conn.prepare(
            "SELECT id, timestamp, label, kind, payload_json, diff_preview
             FROM undo_log WHERE undone = 0 ORDER BY id DESC LIMIT 1",
        )?;
        let mut rows = stmt.query_map([], |r| {
            Ok(Self::decode_row(
                r.get(0)?,
                r.get(1)?,
                r.get(2)?,
                r.get(3)?,
                r.get(4)?,
                r.get(5)?,
            ))
        })?;
        match rows.next() {
            Some(res) => Ok(Some(res?)),
            None => Ok(None),
        }
    }

    pub fn list_pending(&self, limit: usize) -> rusqlite::Result<Vec<UndoEntry>> {
        let _guard = self.lock.lock().unwrap();
        let conn = self.connect()?;
        let mut stmt = conn.prepare(
            "SELECT id, timestamp, label, kind, payload_json, diff_preview
             FROM undo_log WHERE undone = 0 ORDER BY id DESC LIMIT ?1",
        )?;
        let rows = stmt.query_map(params![limit as i64], |r| {
            Ok(Self::decode_row(
                r.get(0)?,
                r.get(1)?,
                r.get(2)?,
                r.get(3)?,
                r.get(4)?,
                r.get(5)?,
            ))
        })?;
        rows.collect()
    }

    pub fn mark_undone(&self, entry_id: i64) -> rusqlite::Result<()> {
        let _guard = self.lock.lock().unwrap();
        let conn = self.connect()?;
        conn.execute("UPDATE undo_log SET undone = 1 WHERE id = ?1", params![entry_id])?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_persistent_undo_db() {
        let tmp = tempfile::tempdir().unwrap();
        let db = PersistentUndoDB::new(Some(&tmp.path().join("undo.db")), 10).unwrap();
        let mut rec = UndoRecord::new("Rename a -> b", "rename");
        rec.pairs.push(("/tmp/a".into(), "/tmp/b".into()));
        let id = db.push(&rec).unwrap();

        let latest = db.peek_latest().unwrap().unwrap();
        assert_eq!(latest.id, id);
        assert_eq!(latest.record.pairs.len(), 1);

        db.mark_undone(id).unwrap();
        assert!(db.peek_latest().unwrap().is_none());
    }

    #[test]
    fn test_snapshot_roundtrip() {
        let tmp = tempfile::tempdir().unwrap();
        let target = tmp.path().join("proj");
        fs::create_dir_all(&target).unwrap();
        fs::write(target.join("a.txt"), "v1").unwrap();

        let store = TimeTravelStore::with_root(tmp.path().join("history"), 64, 5);
        let snap = store.create_snapshot(&target, "initial").unwrap();
        assert_eq!(snap.file_count, 1);

        fs::write(target.join("b.txt"), "v2").unwrap();
        let diff = store.diff_snapshot(&snap, None);
        assert_eq!(diff.added, vec!["b.txt".to_string()]);
    }
}
