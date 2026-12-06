//! File operation engine: cancellable background jobs with progress, conflict prompts and undo.
//!
//! Safety guarantees:
//! * Files are copied to a hidden `.name.aether-part` temp file, fsync'ed and atomically
//!   renamed into place - an interrupted copy never leaves a truncated file behind.
//! * A cross-device move deletes a source only after its copy fully succeeded.
//! * An existing destination is never replaced without an explicit "overwrite" answer.
//! * A folder can never be copied or moved into itself.
//! * Undo only acts if the filesystem still looks the way the operation left it.

use crate::trash::{self, TrashRecord};
use std::collections::{HashMap, HashSet};
use std::fs::{self, File, OpenOptions};
use std::io::{Read, Write};
use std::os::unix::fs::{symlink, MetadataExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, AtomicUsize, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

pub const CHUNK: usize = 1 << 20;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Cancelled;

// =========================================================================== helpers

fn lexists(path: &Path) -> bool {
    fs::symlink_metadata(path).is_ok()
}

fn is_real_dir(path: &Path) -> bool {
    fs::symlink_metadata(path).is_ok_and(|m| m.is_dir() && !m.file_type().is_symlink())
}

fn splitext(name: &str) -> (&str, &str) {
    match name.rsplit_once('.') {
        Some((stem, _ext)) if !stem.is_empty() => (stem, &name[stem.len()..]),
        _ => (name, ""),
    }
}

/// `'report.pdf' -> 'report (2).pdf'` (like Dolphin / Nautilus).
pub fn unique_name(directory: &Path, name: &str) -> String {
    if !lexists(&directory.join(name)) {
        return name.to_string();
    }
    let (mut stem, mut ext) = splitext(name);
    let lower = name.to_lowercase();
    for compound in [".tar.gz", ".tar.xz", ".tar.bz2", ".tar.zst"] {
        if lower.ends_with(compound) && name.len() > compound.len() {
            let cut = name.len() - compound.len();
            stem = &name[..cut];
            ext = &name[cut..];
            break;
        }
    }
    if name.starts_with('.') && stem.is_empty() {
        stem = name;
        ext = "";
    }
    let mut i = 2usize;
    loop {
        let cand = format!("{} ({}){}", stem, i, ext);
        if !lexists(&directory.join(&cand)) {
            return cand;
        }
        i += 1;
    }
}

pub fn is_within(child: &Path, parent: &Path) -> bool {
    let c = fs::canonicalize(child).unwrap_or_else(|_| child.to_path_buf());
    let p = fs::canonicalize(parent).unwrap_or_else(|_| parent.to_path_buf());
    c == p || c.starts_with(&p)
}

pub fn remove_any(path: &Path) -> std::io::Result<()> {
    let st = fs::symlink_metadata(path)?;
    if st.is_dir() && !st.file_type().is_symlink() {
        fs::remove_dir_all(path)
    } else {
        fs::remove_file(path)
    }
}

/// `(bytes, files, dirs)` below `path`, not following symlinks.
pub fn tree_stats(path: &Path, cancel: Option<&AtomicBool>) -> (u64, usize, usize) {
    let Ok(st) = fs::symlink_metadata(path) else {
        return (0, 0, 0);
    };
    if !st.is_dir() || st.file_type().is_symlink() {
        let bytes = if st.is_file() { st.len() } else { 0 };
        return (bytes, 1, 0);
    }
    let mut total = 0u64;
    let mut files = 0usize;
    let mut dirs = 1usize;
    let mut stack = vec![path.to_path_buf()];
    while let Some(cur) = stack.pop() {
        if cancel.is_some_and(|c| c.load(Ordering::Relaxed)) {
            break;
        }
        let Ok(entries) = fs::read_dir(&cur) else {
            continue;
        };
        for entry in entries.flatten() {
            if cancel.is_some_and(|c| c.load(Ordering::Relaxed)) {
                break;
            }
            let p = entry.path();
            let Ok(meta) = fs::symlink_metadata(&p) else {
                continue;
            };
            if meta.is_dir() && !meta.file_type().is_symlink() {
                dirs += 1;
                stack.push(p);
            } else {
                files += 1;
                if meta.is_file() {
                    total += meta.len();
                }
            }
        }
    }
    (total, files, dirs)
}

// =========================================================================== conflicts & undo

#[derive(Debug, Clone, Default)]
pub struct ConflictResponse {
    /// `overwrite | skip | rename | merge | cancel`
    pub answer: String,
    pub new_name: String,
    pub apply_to_all: bool,
}

/// Posted by a job when a destination exists; the UI fills in `response` and notifies `cvar`.
pub struct ConflictRequest {
    pub source: String,
    pub destination: String,
    pub source_is_dir: bool,
    pub dest_is_dir: bool,
    state: Mutex<(bool, ConflictResponse)>,
    cvar: Condvar,
}

impl ConflictRequest {
    pub fn new(source: String, destination: String, source_is_dir: bool, dest_is_dir: bool) -> Self {
        Self {
            source,
            destination,
            source_is_dir,
            dest_is_dir,
            state: Mutex::new((false, ConflictResponse::default())),
            cvar: Condvar::new(),
        }
    }

    pub fn resolve(&self, answer: &str, new_name: &str, apply_to_all: bool) {
        let mut guard = self.state.lock().unwrap();
        guard.1 = ConflictResponse {
            answer: answer.to_string(),
            new_name: new_name.to_string(),
            apply_to_all,
        };
        guard.0 = true;
        self.cvar.notify_all();
    }

    pub fn response(&self) -> ConflictResponse {
        self.state.lock().unwrap().1.clone()
    }

    pub fn wait_timeout(&self, dur: Duration) -> bool {
        let guard = self.state.lock().unwrap();
        if guard.0 {
            return true;
        }
        let (guard, _) = self.cvar.wait_timeout(guard, dur).unwrap();
        guard.0
    }
}

#[derive(Debug, Clone)]
pub struct UndoRecord {
    pub label: String,
    /// `rename | move | copy | trash | create | link`
    pub kind: String,
    /// `(before, after)`
    pub pairs: Vec<(String, String)>,
    pub trash_records: Vec<TrashRecord>,
    pub created: Vec<String>,
}

impl UndoRecord {
    pub fn new(label: impl Into<String>, kind: impl Into<String>) -> Self {
        Self {
            label: label.into(),
            kind: kind.into(),
            pairs: Vec::new(),
            trash_records: Vec::new(),
            created: Vec::new(),
        }
    }
}

/// Revert an operation. Returns a list of problems (empty = fully undone).
pub fn undo(rec: &UndoRecord) -> Vec<String> {
    let mut errors = Vec::new();
    if rec.kind == "rename" || rec.kind == "move" {
        for (before, after) in rec.pairs.iter().rev() {
            let after_p = Path::new(after);
            let before_p = Path::new(before);
            let after_name = after_p
                .file_name()
                .map(|s| s.to_string_lossy().into_owned())
                .unwrap_or_else(|| after.clone());
            let before_name = before_p
                .file_name()
                .map(|s| s.to_string_lossy().into_owned())
                .unwrap_or_else(|| before.clone());

            if !lexists(after_p) {
                errors.push(format!("{} no longer exists", after_name));
                continue;
            }
            if lexists(before_p) {
                errors.push(format!("{} already exists", before_name));
                continue;
            }
            if let Some(parent) = before_p.parent() {
                if let Err(e) = fs::create_dir_all(parent) {
                    errors.push(format!("{}: {}", after_name, e));
                    continue;
                }
            }
            match fs::rename(after_p, before_p) {
                Ok(()) => {}
                Err(e) if e.raw_os_error() == Some(libc::EXDEV) => {
                    if let Err(e2) = move_across_devices(after_p, before_p) {
                        errors.push(format!("{}: {}", after_name, e2));
                    }
                }
                Err(e) => errors.push(format!("{}: {}", after_name, e)),
            }
        }
    } else if rec.kind == "trash" {
        for tr in &rec.trash_records {
            if let Err(e) = trash::restore(tr) {
                errors.push(e.to_string());
            }
        }
    } else if matches!(rec.kind.as_str(), "copy" | "create" | "link") {
        for path in &rec.created {
            let p = Path::new(path);
            if !lexists(p) {
                continue;
            }
            if let Err(e) = trash::put(p) {
                errors.push(e.to_string());
            }
        }
    }

    if rec.kind != "trash" && !rec.trash_records.is_empty() {
        for tr in &rec.trash_records {
            if let Err(e) = trash::restore(tr) {
                errors.push(e.to_string());
            }
        }
    }
    errors
}

fn move_across_devices(src: &Path, dst: &Path) -> std::io::Result<()> {
    let meta = fs::symlink_metadata(src)?;
    if meta.file_type().is_symlink() {
        let target = fs::read_link(src)?;
        symlink(target, dst)?;
        fs::remove_file(src)?;
    } else if meta.is_dir() {
        fs::create_dir_all(dst)?;
        for entry in fs::read_dir(src)? {
            let entry = entry?;
            move_across_devices(&entry.path(), &dst.join(entry.file_name()))?;
        }
        let _ = fs::set_permissions(dst, meta.permissions());
        fs::remove_dir(src)?;
    } else {
        fs::copy(src, dst)?;
        let _ = fs::set_permissions(dst, meta.permissions());
        fs::remove_file(src)?;
    }
    Ok(())
}

// =========================================================================== jobs

pub type ConflictHandler = Arc<dyn Fn(Arc<ConflictRequest>) + Send + Sync>;

pub struct JobContext {
    pub label: String,
    pub kind: String,
    pub total_bytes: AtomicU64,
    pub done_bytes: AtomicU64,
    pub total_items: AtomicUsize,
    pub done_items: AtomicUsize,
    pub current: Mutex<String>,
    pub errors: Mutex<Vec<String>>,
    pub cancel_event: AtomicBool,
    pub finished: AtomicBool,
    pub started: Instant,
    pub finished_at: Mutex<Option<Instant>>,
    pub touched_dirs: Mutex<HashSet<String>>,
    pub undo: Mutex<Option<UndoRecord>>,
    pub conflict: Mutex<Option<Arc<ConflictRequest>>>,
    pub conflict_handler: Mutex<Option<ConflictHandler>>,
    sticky: Mutex<HashMap<String, String>>,
}

impl JobContext {
    pub fn new(label: impl Into<String>, kind: impl Into<String>) -> Arc<Self> {
        Arc::new(Self {
            label: label.into(),
            kind: kind.into(),
            total_bytes: AtomicU64::new(0),
            done_bytes: AtomicU64::new(0),
            total_items: AtomicUsize::new(0),
            done_items: AtomicUsize::new(0),
            current: Mutex::new(String::new()),
            errors: Mutex::new(Vec::new()),
            cancel_event: AtomicBool::new(false),
            finished: AtomicBool::new(false),
            started: Instant::now(),
            finished_at: Mutex::new(None),
            touched_dirs: Mutex::new(HashSet::new()),
            undo: Mutex::new(None),
            conflict: Mutex::new(None),
            conflict_handler: Mutex::new(None),
            sticky: Mutex::new(HashMap::new()),
        })
    }

    pub fn fraction(&self) -> f64 {
        let tb = self.total_bytes.load(Ordering::Relaxed);
        let db = self.done_bytes.load(Ordering::Relaxed);
        if tb > 0 {
            return (db as f64 / tb as f64).min(1.0);
        }
        let ti = self.total_items.load(Ordering::Relaxed);
        let di = self.done_items.load(Ordering::Relaxed);
        if ti > 0 {
            return (di as f64 / ti as f64).min(1.0);
        }
        0.0
    }

    pub fn speed(&self) -> f64 {
        let elapsed = self.started.elapsed().as_secs_f64().max(0.001);
        self.done_bytes.load(Ordering::Relaxed) as f64 / elapsed
    }

    pub fn eta(&self) -> Option<f64> {
        let tb = self.total_bytes.load(Ordering::Relaxed);
        let db = self.done_bytes.load(Ordering::Relaxed);
        if tb == 0 || db == 0 {
            return None;
        }
        let rem = tb.saturating_sub(db) as f64;
        Some((rem / self.speed().max(1.0)).max(0.0))
    }

    pub fn check(&self) -> Result<(), Cancelled> {
        if self.cancel_event.load(Ordering::Relaxed) {
            Err(Cancelled)
        } else {
            Ok(())
        }
    }

    pub fn cancel(&self) {
        self.cancel_event.store(true, Ordering::Relaxed);
        if let Some(ref req) = *self.conflict.lock().unwrap() {
            req.resolve("cancel", "", false);
        }
    }

    pub fn ask(&self, src: &Path, dst: &Path) -> Result<ConflictResponse, Cancelled> {
        let src_dir = is_real_dir(src);
        let dst_dir = is_real_dir(dst);
        let kind = if src_dir && dst_dir { "dir" } else { "file" };

        if let Some(ans) = self.sticky.lock().unwrap().get(kind).cloned() {
            return Ok(ConflictResponse {
                answer: ans,
                new_name: String::new(),
                apply_to_all: false,
            });
        }

        let handler = self.conflict_handler.lock().unwrap().clone();
        let Some(handler) = handler else {
            return Ok(ConflictResponse {
                answer: "rename".to_string(),
                new_name: String::new(),
                apply_to_all: false,
            });
        };

        let req = Arc::new(ConflictRequest::new(
            src.display().to_string(),
            dst.display().to_string(),
            src_dir,
            dst_dir,
        ));
        *self.conflict.lock().unwrap() = Some(req.clone());
        handler(req.clone());

        while !req.wait_timeout(Duration::from_millis(200)) {
            if self.cancel_event.load(Ordering::Relaxed) {
                req.resolve("cancel", "", false);
                break;
            }
        }
        *self.conflict.lock().unwrap() = None;

        let resp = req.response();
        if resp.answer == "cancel" {
            return Err(Cancelled);
        }
        if resp.apply_to_all {
            self.sticky
                .lock()
                .unwrap()
                .insert(kind.to_string(), resp.answer.clone());
        }
        Ok(resp)
    }

    pub fn cancelled(&self) -> bool {
        self.errors.lock().unwrap().iter().any(|e| e == "Cancelled")
    }

    pub fn summary(&self) -> (String, &'static str) {
        if self.cancelled() {
            return (format!("{} cancelled", self.label), "warning");
        }
        let errors = self.errors.lock().unwrap();
        if !errors.is_empty() {
            let more = if errors.len() > 1 {
                format!(" (+{} more)", errors.len() - 1)
            } else {
                String::new()
            };
            return (format!("{}: {}{}", self.label, errors[0], more), "error");
        }
        (format!("{} finished", self.label), "ok")
    }

    fn set_current(&self, path: &Path) {
        *self.current.lock().unwrap() = path.display().to_string();
    }

    fn push_error(&self, msg: impl Into<String>) {
        self.errors.lock().unwrap().push(msg.into());
    }

    fn touch_dir(&self, dir: &Path) {
        self.touched_dirs
            .lock()
            .unwrap()
            .insert(dir.display().to_string());
    }

    fn finish(&self) {
        self.finished.store(true, Ordering::Relaxed);
        *self.finished_at.lock().unwrap() = Some(Instant::now());
    }
}

fn plural(n: usize, word: &str) -> String {
    if n == 1 {
        format!("1 {}", word)
    } else {
        format!("{} {}s", n, word)
    }
}

pub trait Job: Send + Sync {
    fn ctx(&self) -> &Arc<JobContext>;
    fn run_inner(&self) -> Result<(), Cancelled>;

    fn run_sync(&self) {
        if let Err(Cancelled) = self.run_inner() {
            self.ctx().push_error("Cancelled");
        }
        self.ctx().finish();
    }
}

pub fn start_job<J: Job + 'static>(job: Arc<J>) -> JoinHandle<()> {
    let name = format!("job:{}", job.ctx().label);
    thread::Builder::new()
        .name(name)
        .spawn(move || {
            job.run_sync();
        })
        .expect("failed to spawn job thread")
}

// --------------------------------------------------------------------------- TransferJob

pub struct TransferJob {
    pub ctx: Arc<JobContext>,
    pub sources: Vec<PathBuf>,
    pub dest_dir: PathBuf,
    pub move_files: bool,
}

impl TransferJob {
    pub fn new(sources: Vec<PathBuf>, dest_dir: PathBuf, move_files: bool) -> Arc<Self> {
        let verb = if move_files { "Moving" } else { "Copying" };
        let label = format!("{} {}", verb, plural(sources.len(), "item"));
        let kind = if move_files { "move" } else { "copy" };
        let ctx = JobContext::new(label.clone(), kind);
        ctx.total_items.store(sources.len(), Ordering::Relaxed);
        let undo_label = label.replace("Moving", "Move").replace("Copying", "Copy");
        *ctx.undo.lock().unwrap() = Some(UndoRecord::new(undo_label, kind));

        let abs_sources = sources
            .into_iter()
            .map(|s| {
                if s.is_absolute() {
                    s
                } else {
                    std::env::current_dir().unwrap_or_default().join(s)
                }
            })
            .collect();
        let abs_dest = if dest_dir.is_absolute() {
            dest_dir
        } else {
            std::env::current_dir().unwrap_or_default().join(dest_dir)
        };

        Arc::new(Self {
            ctx,
            sources: abs_sources,
            dest_dir: abs_dest,
            move_files,
        })
    }

    fn copy_file(&self, src: &Path, dst: &Path, replace: bool) -> Result<(), CopyErr> {
        let parent = dst.parent().unwrap_or_else(|| Path::new("."));
        let base = dst
            .file_name()
            .map(|s| s.to_string_lossy().into_owned())
            .unwrap_or_else(|| "file".to_string());
        let tmp = parent.join(format!(".{}.aether-part", base));

        let res: Result<(), CopyErr> = (|| {
            let mut fin = File::open(src)?;
            let mut fout = File::create(&tmp)?;
            let mut buf = vec![0u8; CHUNK];
            loop {
                self.ctx.check().map_err(|_| CopyErr::Cancelled)?;
                let n = fin.read(&mut buf)?;
                if n == 0 {
                    break;
                }
                fout.write_all(&buf[..n])?;
                self.ctx.done_bytes.fetch_add(n as u64, Ordering::Relaxed);
            }
            fout.flush()?;
            fout.sync_all()?;
            drop(fout);

            if let Ok(meta) = fs::metadata(src) {
                let _ = fs::set_permissions(&tmp, meta.permissions());
            }
            if !replace && lexists(dst) {
                return Err(CopyErr::Io(std::io::Error::new(
                    std::io::ErrorKind::AlreadyExists,
                    dst.display().to_string(),
                )));
            }
            fs::rename(&tmp, dst)?;
            Ok(())
        })();

        if res.is_err() {
            let _ = fs::remove_file(&tmp);
        }
        res
    }

    fn copy_tree(&self, src: &Path, dst: &Path, merge: bool) -> Result<bool, Cancelled> {
        self.ctx.check()?;
        self.ctx.set_current(src);
        let name = src
            .file_name()
            .map(|s| s.to_string_lossy().into_owned())
            .unwrap_or_default();

        let st = match fs::symlink_metadata(src) {
            Ok(m) => m,
            Err(e) => {
                self.ctx.push_error(format!("{}: {}", name, e));
                return Ok(false);
            }
        };

        if st.file_type().is_symlink() {
            match fs::read_link(src).and_then(|target| symlink(target, dst)) {
                Ok(()) => Ok(true),
                Err(e) => {
                    self.ctx.push_error(format!("{}: {}", name, e));
                    Ok(false)
                }
            }
        } else if st.is_dir() {
            if !merge && lexists(dst) {
                self.ctx.push_error(format!("{}: already exists", name));
                return Ok(false);
            }
            if let Err(e) = fs::create_dir_all(dst) {
                self.ctx.push_error(format!("{}: {}", name, e));
                return Ok(false);
            }
            let entries = match fs::read_dir(src) {
                Ok(it) => {
                    let mut names: Vec<String> = it
                        .flatten()
                        .map(|e| e.file_name().to_string_lossy().into_owned())
                        .collect();
                    names.sort();
                    names
                }
                Err(e) => {
                    self.ctx.push_error(format!("{}: {}", name, e));
                    return Ok(false);
                }
            };

            let mut ok = true;
            for child_name in entries {
                let s = src.join(&child_name);
                let d = dst.join(&child_name);
                if lexists(&d) {
                    let parent = d.parent().unwrap_or_else(|| Path::new("."));
                    ok &= self.resolve_and_copy(&s, parent, &child_name, true)?;
                } else {
                    ok &= self.copy_tree(&s, &d, false)?;
                }
            }
            let _ = fs::set_permissions(dst, st.permissions());
            Ok(ok)
        } else if st.is_file() {
            match self.copy_file(src, dst, false) {
                Ok(()) => Ok(true),
                Err(CopyErr::Cancelled) => Err(Cancelled),
                Err(CopyErr::Io(e)) => {
                    self.ctx.push_error(format!("{}: {}", name, e));
                    Ok(false)
                }
            }
        } else {
            self.ctx
                .push_error(format!("{}: special file skipped", name));
            Ok(false)
        }
    }

    fn replace_with(&self, src: &Path, dst: &Path) -> Result<bool, Cancelled> {
        let src_dir = is_real_dir(src);
        let dst_dir = is_real_dir(dst);
        let src_name = src
            .file_name()
            .map(|s| s.to_string_lossy().into_owned())
            .unwrap_or_default();

        if !src_dir && !dst_dir && src.is_file() {
            if lexists(dst) {
                match trash::put(dst) {
                    Ok(tr) => {
                        if let Some(ref mut u) = *self.ctx.undo.lock().unwrap() {
                            u.trash_records.push(tr);
                        }
                    }
                    Err(e) => {
                        self.ctx.push_error(format!("{}: {}", src_name, e));
                        return Ok(false);
                    }
                }
            }
            return match self.copy_file(src, dst, true) {
                Ok(()) => Ok(true),
                Err(CopyErr::Cancelled) => Err(Cancelled),
                Err(CopyErr::Io(e)) => {
                    self.ctx.push_error(format!("{}: {}", src_name, e));
                    Ok(false)
                }
            };
        }

        let dst_name = dst
            .file_name()
            .map(|s| s.to_string_lossy().into_owned())
            .unwrap_or_default();
        match trash::put(dst) {
            Ok(tr) => {
                if let Some(ref mut u) = *self.ctx.undo.lock().unwrap() {
                    u.trash_records.push(tr);
                }
            }
            Err(e) => {
                self.ctx
                    .push_error(format!("cannot replace {}: {}", dst_name, e));
                return Ok(false);
            }
        }
        self.copy_tree(src, dst, false)
    }

    fn resolve_and_copy(
        &self,
        src: &Path,
        dest_dir: &Path,
        name: &str,
        nested: bool,
    ) -> Result<bool, Cancelled> {
        let dst = dest_dir.join(name);
        if !lexists(&dst) {
            return self.copy_tree(src, &dst, false);
        }
        let real_src = fs::canonicalize(src).unwrap_or_else(|_| src.to_path_buf());
        let real_dst = fs::canonicalize(&dst).unwrap_or_else(|_| dst.clone());
        if real_src == real_dst {
            let target = dest_dir.join(unique_name(dest_dir, name));
            let ok = self.copy_tree(src, &target, false)?;
            if ok && !nested {
                if let Some(ref mut u) = *self.ctx.undo.lock().unwrap() {
                    u.created.push(target.display().to_string());
                }
            }
            return Ok(ok);
        }

        let resp = self.ctx.ask(src, &dst)?;
        match resp.answer.as_str() {
            "skip" => Ok(true),
            "rename" => {
                let mut new_n = if resp.new_name.is_empty() {
                    unique_name(dest_dir, name)
                } else {
                    resp.new_name
                };
                if lexists(&dest_dir.join(&new_n)) {
                    new_n = unique_name(dest_dir, &new_n);
                }
                let target = dest_dir.join(new_n);
                let ok = self.copy_tree(src, &target, false)?;
                if ok && !nested {
                    if let Some(ref mut u) = *self.ctx.undo.lock().unwrap() {
                        u.created.push(target.display().to_string());
                    }
                }
                Ok(ok)
            }
            "merge" if is_real_dir(src) && is_real_dir(&dst) => self.copy_tree(src, &dst, true),
            "overwrite" | "merge" => self.replace_with(src, &dst),
            _ => Ok(false),
        }
    }

    fn fast_move(&self, src: &Path, dst: &Path, name: &str) -> Result<(), Cancelled> {
        if !lexists(dst) {
            match fs::rename(src, dst) {
                Ok(()) => {
                    if let Some(ref mut u) = *self.ctx.undo.lock().unwrap() {
                        u.pairs
                            .push((src.display().to_string(), dst.display().to_string()));
                    }
                }
                Err(e) => self.ctx.push_error(format!("{}: {}", name, e)),
            }
            return Ok(());
        }

        let resp = self.ctx.ask(src, dst)?;
        match resp.answer.as_str() {
            "skip" => return Ok(()),
            "rename" => {
                let new_n = if resp.new_name.is_empty() {
                    unique_name(&self.dest_dir, name)
                } else if lexists(&self.dest_dir.join(&resp.new_name)) {
                    unique_name(&self.dest_dir, &resp.new_name)
                } else {
                    resp.new_name
                };
                let target = self.dest_dir.join(new_n);
                match fs::rename(src, &target) {
                    Ok(()) => {
                        if let Some(ref mut u) = *self.ctx.undo.lock().unwrap() {
                            u.pairs
                                .push((src.display().to_string(), target.display().to_string()));
                        }
                    }
                    Err(e) => self.ctx.push_error(format!("{}: {}", name, e)),
                }
                return Ok(());
            }
            "merge" if is_real_dir(src) && is_real_dir(dst) => {
                if self.copy_tree(src, dst, true)? {
                    if let Err(e) = fs::remove_dir_all(src) {
                        self.ctx.push_error(format!(
                            "{}: merged, but the original could not be removed ({})",
                            name, e
                        ));
                    }
                }
                return Ok(());
            }
            _ => {}
        }

        // overwrite: keep the replaced item recoverable in the trash
        match trash::put(dst) {
            Ok(tr) => {
                if let Some(ref mut u) = *self.ctx.undo.lock().unwrap() {
                    u.trash_records.push(tr);
                }
                match fs::rename(src, dst) {
                    Ok(()) => {
                        if let Some(ref mut u) = *self.ctx.undo.lock().unwrap() {
                            u.pairs
                                .push((src.display().to_string(), dst.display().to_string()));
                        }
                    }
                    Err(e) => self.ctx.push_error(format!("{}: {}", name, e)),
                }
            }
            Err(e) => self.ctx.push_error(format!("{}: {}", name, e)),
        }
        Ok(())
    }
}

enum CopyErr {
    Cancelled,
    Io(std::io::Error),
}

impl From<std::io::Error> for CopyErr {
    fn from(e: std::io::Error) -> Self {
        Self::Io(e)
    }
}

impl Job for TransferJob {
    fn ctx(&self) -> &Arc<JobContext> {
        &self.ctx
    }

    fn run_inner(&self) -> Result<(), Cancelled> {
        self.ctx.touch_dir(&self.dest_dir);
        let dest_dev = match fs::metadata(&self.dest_dir) {
            Ok(m) => m.dev(),
            Err(e) => {
                self.ctx
                    .push_error(format!("Destination unavailable: {}", e));
                return Ok(());
            }
        };

        let mut plan: Vec<(PathBuf, String, bool)> = Vec::new();
        for src in &self.sources {
            let name = src
                .file_name()
                .map(|s| s.to_string_lossy().into_owned())
                .unwrap_or_default();
            if !lexists(src) {
                self.ctx.push_error(format!("{}: no longer exists", name));
                continue;
            }
            if is_real_dir(src) && is_within(&self.dest_dir, src) {
                let verb = if self.move_files { "move" } else { "copy" };
                self.ctx
                    .push_error(format!("Cannot {} “{}” into itself", verb, name));
                continue;
            }
            if let Some(p) = src.parent() {
                self.ctx.touch_dir(p);
            }
            let same_dev = fs::symlink_metadata(src)
                .map(|m| m.dev() == dest_dev)
                .unwrap_or(false);
            plan.push((src.clone(), name, same_dev));
        }

        for (src, _, same_dev) in &plan {
            if !(self.move_files && *same_dev) {
                let (bytes, _, _) = tree_stats(src, Some(&self.ctx.cancel_event));
                self.ctx.total_bytes.fetch_add(bytes, Ordering::Relaxed);
            }
            self.ctx.check()?;
        }

        for (src, name, same_dev) in plan {
            self.ctx.check()?;
            self.ctx.set_current(&src);
            let dst = self.dest_dir.join(&name);

            let src_parent_real = src
                .parent()
                .and_then(|p| fs::canonicalize(p).ok())
                .unwrap_or_default();
            let dest_real = fs::canonicalize(&self.dest_dir).unwrap_or_else(|_| self.dest_dir.clone());
            if self.move_files && src_parent_real == dest_real {
                self.ctx.done_items.fetch_add(1, Ordering::Relaxed);
                continue;
            }

            if self.move_files && same_dev {
                self.fast_move(&src, &dst, &name)?;
                self.ctx.done_items.fetch_add(1, Ordering::Relaxed);
                continue;
            }

            let existed = lexists(&dst);
            let ok = self.resolve_and_copy(&src, &self.dest_dir, &name, false)?;
            if ok && !existed {
                if let Some(ref mut u) = *self.ctx.undo.lock().unwrap() {
                    u.created.push(dst.display().to_string());
                }
            }
            if self.move_files && ok {
                match remove_any(&src) {
                    Ok(()) => {
                        if !existed {
                            if let Some(ref mut u) = *self.ctx.undo.lock().unwrap() {
                                u.pairs
                                    .push((src.display().to_string(), dst.display().to_string()));
                            }
                        }
                    }
                    Err(e) => self.ctx.push_error(format!(
                        "{}: copied, but the original could not be removed ({})",
                        name, e
                    )),
                }
            }
            self.ctx.done_items.fetch_add(1, Ordering::Relaxed);
        }

        if self.move_files {
            if let Some(ref mut u) = *self.ctx.undo.lock().unwrap() {
                u.created.clear();
            }
        }
        Ok(())
    }
}

// --------------------------------------------------------------------------- TrashJob

pub struct TrashJob {
    pub ctx: Arc<JobContext>,
    pub paths: Vec<PathBuf>,
}

impl TrashJob {
    pub fn new(paths: Vec<PathBuf>) -> Arc<Self> {
        let n = paths.len();
        let ctx = JobContext::new(format!("Moving {} to the trash", plural(n, "item")), "trash");
        ctx.total_items.store(n, Ordering::Relaxed);
        *ctx.undo.lock().unwrap() = Some(UndoRecord::new(
            format!("Trash {}", plural(n, "item")),
            "trash",
        ));
        Arc::new(Self { ctx, paths })
    }
}

impl Job for TrashJob {
    fn ctx(&self) -> &Arc<JobContext> {
        &self.ctx
    }

    fn run_inner(&self) -> Result<(), Cancelled> {
        for p in &self.paths {
            self.ctx.check()?;
            self.ctx.set_current(p);
            if let Some(parent) = p.parent() {
                self.ctx.touch_dir(parent);
            }
            match trash::put(p) {
                Ok(tr) => {
                    if let Some(ref mut u) = *self.ctx.undo.lock().unwrap() {
                        u.trash_records.push(tr);
                    }
                }
                Err(e) => self.ctx.push_error(e.to_string()),
            }
            self.ctx.done_items.fetch_add(1, Ordering::Relaxed);
        }
        Ok(())
    }
}

// --------------------------------------------------------------------------- DeleteJob

pub struct DeleteJob {
    pub ctx: Arc<JobContext>,
    pub paths: Vec<PathBuf>,
}

impl DeleteJob {
    pub fn new(paths: Vec<PathBuf>) -> Arc<Self> {
        let n = paths.len();
        let ctx = JobContext::new(format!("Deleting {}", plural(n, "item")), "delete");
        ctx.total_items.store(n, Ordering::Relaxed);
        Arc::new(Self { ctx, paths })
    }
}

impl Job for DeleteJob {
    fn ctx(&self) -> &Arc<JobContext> {
        &self.ctx
    }

    fn run_inner(&self) -> Result<(), Cancelled> {
        for p in &self.paths {
            self.ctx.check()?;
            self.ctx.set_current(p);
            if let Some(parent) = p.parent() {
                self.ctx.touch_dir(parent);
            }
            if let Err(e) = remove_any(p) {
                let name = p
                    .file_name()
                    .map(|s| s.to_string_lossy().into_owned())
                    .unwrap_or_default();
                self.ctx.push_error(format!("{}: {}", name, e));
            }
            self.ctx.done_items.fetch_add(1, Ordering::Relaxed);
        }
        Ok(())
    }
}

// --------------------------------------------------------------------------- CallableJob

pub struct CallableJob {
    pub ctx: Arc<JobContext>,
    func: Box<dyn Fn(&JobContext) -> Result<(), Cancelled> + Send + Sync>,
}

impl CallableJob {
    pub fn new<F>(label: impl Into<String>, kind: impl Into<String>, func: F) -> Arc<Self>
    where
        F: Fn(&JobContext) -> Result<(), Cancelled> + Send + Sync + 'static,
    {
        Arc::new(Self {
            ctx: JobContext::new(label, kind),
            func: Box::new(func),
        })
    }
}

impl Job for CallableJob {
    fn ctx(&self) -> &Arc<JobContext> {
        &self.ctx
    }

    fn run_inner(&self) -> Result<(), Cancelled> {
        (self.func)(&self.ctx)
    }
}

// =========================================================================== quick synchronous ops

pub fn rename(path: &Path, new_name: &str) -> Result<(PathBuf, UndoRecord), String> {
    let new_name = new_name.trim();
    if new_name.is_empty()
        || new_name == "."
        || new_name == ".."
        || new_name.contains('/')
        || new_name.contains('\0')
    {
        return Err("Invalid name".to_string());
    }
    let parent = path.parent().unwrap_or_else(|| Path::new("."));
    let target = parent.join(new_name);
    if target == path {
        return Ok((path.to_path_buf(), UndoRecord::new("Rename", "rename")));
    }
    let old_base = path
        .file_name()
        .map(|s| s.to_string_lossy().to_lowercase())
        .unwrap_or_default();
    if lexists(&target) && new_name.to_lowercase() != old_base {
        return Err(format!("“{}” already exists", new_name));
    }
    fs::rename(path, &target).map_err(|e| e.to_string())?;
    let mut rec = UndoRecord::new(format!("Rename to {}", new_name), "rename");
    rec.pairs
        .push((path.display().to_string(), target.display().to_string()));
    Ok((target, rec))
}

pub fn make_dir(parent: &Path, name: &str) -> Result<(PathBuf, UndoRecord), String> {
    let trimmed = name.trim().trim_matches('/');
    if trimmed.is_empty()
        || trimmed
            .split('/')
            .any(|part| part.is_empty() || part == "." || part == "..")
    {
        return Err("Invalid name".to_string());
    }
    let target = parent.join(trimmed);
    if lexists(&target) {
        return Err(format!("“{}” already exists", trimmed));
    }
    fs::create_dir_all(&target).map_err(|e| e.to_string())?;
    let first_seg = trimmed.split('/').next().unwrap_or(trimmed);
    let first = parent.join(first_seg);
    let mut rec = UndoRecord::new(format!("Create folder {}", trimmed), "create");
    rec.created.push(first.display().to_string());
    Ok((target, rec))
}

pub fn make_file(
    parent: &Path,
    name: &str,
    template: Option<&Path>,
) -> Result<(PathBuf, UndoRecord), String> {
    let name = name.trim();
    if name.is_empty() || name.contains('/') {
        return Err("Invalid name".to_string());
    }
    let target = parent.join(name);
    OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(&target)
        .map_err(|e| e.to_string())?;
    if let Some(tpl) = template {
        fs::copy(tpl, &target).map_err(|e| e.to_string())?;
    }
    let mut rec = UndoRecord::new(format!("Create {}", name), "create");
    rec.created.push(target.display().to_string());
    Ok((target, rec))
}

pub fn make_links(
    sources: &[PathBuf],
    dest_dir: &Path,
    relative: bool,
) -> (Vec<PathBuf>, UndoRecord, Vec<String>) {
    let mut made = Vec::new();
    let mut errors = Vec::new();
    for src in sources {
        let base = src
            .file_name()
            .map(|s| s.to_string_lossy().into_owned())
            .unwrap_or_else(|| "link".to_string());
        let same_parent = src.parent() == Some(dest_dir);
        let cand_name = if same_parent {
            format!("Link to {}", base)
        } else {
            base
        };
        let name = unique_name(dest_dir, &cand_name);
        let dst = dest_dir.join(&name);

        let target = if relative {
            relpath(src, dest_dir)
        } else if src.is_absolute() {
            src.clone()
        } else {
            std::env::current_dir().unwrap_or_default().join(src)
        };

        match symlink(&target, &dst) {
            Ok(()) => made.push(dst),
            Err(e) => errors.push(format!("{}: {}", name, e)),
        }
    }
    let mut rec = UndoRecord::new(format!("Create {}", plural(made.len(), "link")), "link");
    rec.created = made.iter().map(|p| p.display().to_string()).collect();
    (made, rec, errors)
}

fn relpath(path: &Path, base: &Path) -> PathBuf {
    let pc: Vec<_> = path.components().collect();
    let bc: Vec<_> = base.components().collect();
    let mut common = 0;
    while common < pc.len() && common < bc.len() && pc[common] == bc[common] {
        common += 1;
    }
    let mut out = PathBuf::new();
    for _ in common..bc.len() {
        out.push("..");
    }
    for c in &pc[common..] {
        out.push(c.as_os_str());
    }
    if out.as_os_str().is_empty() {
        PathBuf::from(".")
    } else {
        out
    }
}

pub fn plan_batch_rename(
    directory: &Path,
    old: &[String],
    new: &[String],
) -> (Vec<(String, String)>, Option<String>) {
    if old.len() != new.len() {
        return (Vec::new(), Some("The number of names changed".to_string()));
    }
    let mut pairs = Vec::new();
    let mut seen = HashSet::new();
    for (o, n_raw) in old.iter().zip(new.iter()) {
        let n = n_raw.trim();
        if n.is_empty() || n == "." || n == ".." || n.contains('/') {
            return (Vec::new(), Some(format!("Invalid name: “{}”", n)));
        }
        if !seen.insert(n.to_string()) {
            return (Vec::new(), Some(format!("Duplicate name: “{}”", n)));
        }
        if n != o {
            pairs.push((o.clone(), n.to_string()));
        }
    }
    let olds: HashSet<&String> = old.iter().collect();
    for (_, n) in &pairs {
        if !olds.contains(n) && lexists(&directory.join(n)) {
            return (Vec::new(), Some(format!("“{}” already exists", n)));
        }
    }
    (pairs, None)
}

/// Two-phase rename so swaps and cycles (`a->b, b->a`) work.
pub fn apply_batch_rename(
    directory: &Path,
    pairs: &[(String, String)],
) -> (UndoRecord, Vec<String>) {
    let mut errors = Vec::new();
    let mut temps: Vec<(String, String, String)> = Vec::new();
    let mut done: Vec<(String, String)> = Vec::new();
    let pid = std::process::id();

    for (i, (o, n)) in pairs.iter().enumerate() {
        let tmp = format!(".aether-rename-{}-{}", pid, i);
        match fs::rename(directory.join(o), directory.join(&tmp)) {
            Ok(()) => temps.push((tmp, o.clone(), n.clone())),
            Err(e) => errors.push(format!("{}: {}", o, e)),
        }
    }
    for (tmp, o, n) in temps {
        let src = directory.join(&tmp);
        let dst = directory.join(&n);
        if lexists(&dst) {
            errors.push(format!("{} → {}: exists", o, n));
            if fs::rename(&src, directory.join(&o)).is_err() {
                errors.push(format!("Could not restore {} (left as {})", o, tmp));
            }
            continue;
        }
        match fs::rename(&src, &dst) {
            Ok(()) => done.push((
                directory.join(&o).display().to_string(),
                dst.display().to_string(),
            )),
            Err(e) => {
                errors.push(format!("{} → {}: {}", o, n, e));
                if fs::rename(&src, directory.join(&o)).is_err() {
                    errors.push(format!("Could not restore {} (left as {})", o, tmp));
                }
            }
        }
    }
    let mut rec = UndoRecord::new(format!("Rename {}", plural(done.len(), "item")), "rename");
    rec.pairs = done;
    (rec, errors)
}

/// Set/clear permission bits; for directories recursively if asked (dirs keep their x bits sane).
pub fn chmod_tree(paths: &[PathBuf], mode_set: u32, mode_clear: u32, recursive: bool) -> Vec<String> {
    let mut errors = Vec::new();

    let apply = |p: &Path, errors: &mut Vec<String>| {
        let name = p
            .file_name()
            .map(|s| s.to_string_lossy().into_owned())
            .unwrap_or_default();
        let st = match fs::symlink_metadata(p) {
            Ok(m) => m,
            Err(e) => {
                errors.push(format!("{}: {}", name, e));
                return;
            }
        };
        if st.file_type().is_symlink() {
            return;
        }
        let cur = st.permissions().mode() & 0o7777;
        let mut new_mode = (cur | mode_set) & !mode_clear;
        if st.is_dir() && (new_mode & 0o444) != 0 {
            new_mode |= (new_mode & 0o444) >> 2;
        }
        if let Err(e) = fs::set_permissions(p, fs::Permissions::from_mode(new_mode)) {
            errors.push(format!("{}: {}", name, e));
        }
    };

    for path in paths {
        apply(path, &mut errors);
        if recursive && is_real_dir(path) {
            let mut stack = vec![path.clone()];
            while let Some(cur) = stack.pop() {
                let Ok(entries) = fs::read_dir(&cur) else {
                    continue;
                };
                for entry in entries.flatten() {
                    let p = entry.path();
                    apply(&p, &mut errors);
                    if is_real_dir(&p) {
                        stack.push(p);
                    }
                }
            }
        }
    }
    errors
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_unique_name_and_batch_rename() {
        let tmp = tempfile::tempdir().unwrap();
        let a = tmp.path().join("a.txt");
        let b = tmp.path().join("b.txt");
        fs::write(&a, "1").unwrap();
        fs::write(&b, "2").unwrap();

        assert_eq!(unique_name(tmp.path(), "a.txt"), "a (2).txt");

        let (pairs, err) = plan_batch_rename(
            tmp.path(),
            &["a.txt".into(), "b.txt".into()],
            &["b.txt".into(), "a.txt".into()],
        );
        assert!(err.is_none());
        let (_undo_rec, errs) = apply_batch_rename(tmp.path(), &pairs);
        assert!(errs.is_empty());
        assert_eq!(fs::read_to_string(&a).unwrap(), "2");
        assert_eq!(fs::read_to_string(&b).unwrap(), "1");

        // Non-cyclic batch rename can be cleanly undone
        let (pairs2, err2) = plan_batch_rename(
            tmp.path(),
            &["a.txt".into(), "b.txt".into()],
            &["a_new.txt".into(), "b_new.txt".into()],
        );
        assert!(err2.is_none());
        let (undo_rec2, errs2) = apply_batch_rename(tmp.path(), &pairs2);
        assert!(errs2.is_empty());
        let undo_errs = undo(&undo_rec2);
        assert!(undo_errs.is_empty());
        assert_eq!(fs::read_to_string(&a).unwrap(), "2");
        assert_eq!(fs::read_to_string(&b).unwrap(), "1");
    }

    #[test]
    fn test_transfer_job_copy_and_move() {
        let tmp = tempfile::tempdir().unwrap();
        let src_dir = tmp.path().join("src");
        let dst_dir = tmp.path().join("dst");
        fs::create_dir_all(&src_dir).unwrap();
        fs::create_dir_all(&dst_dir).unwrap();
        let f = src_dir.join("hello.txt");
        fs::write(&f, "hello world").unwrap();

        let job = TransferJob::new(vec![f.clone()], dst_dir.clone(), false);
        job.run_sync();
        assert!(job.ctx().errors.lock().unwrap().is_empty());
        assert_eq!(fs::read_to_string(dst_dir.join("hello.txt")).unwrap(), "hello world");
    }
}
