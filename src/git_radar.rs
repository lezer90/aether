//! Git branch/status inspection and Import Radar for safe code refactoring.

use std::collections::{HashMap, HashSet};
use std::fs;
use std::path::{Component, Path, PathBuf};
use std::process::Command;
use std::sync::{LazyLock, Mutex};
use std::time::Instant;

pub const CODE_EXTS: &[&str] = &[
    ".py", ".pyi", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".rs", ".go", ".c", ".h", ".cpp",
    ".hpp", ".cc", ".hh",
];

pub const SKIP_DIRS: &[&str] = &[
    ".git",
    "node_modules",
    "__pycache__",
    "venv",
    ".venv",
    ".tox",
    ".mypy_cache",
    ".pytest_cache",
    "dist",
    "build",
    "target",
    ".cache",
];

#[derive(Debug, Clone)]
pub struct GitStatusInfo {
    pub root: String,
    pub branch: String,
    pub dirty_count: usize,
    /// `abs_path -> short badge ('M', 'A', 'U', 'D', 'R', '?')`
    pub file_badges: HashMap<String, String>,
    /// `abs_dir -> summary badge ('M', 'A', 'U', '?')`
    pub dir_badges: HashMap<String, String>,
    pub fetched_at: Option<Instant>,
}

impl Default for GitStatusInfo {
    fn default() -> Self {
        Self {
            root: String::new(),
            branch: String::new(),
            dirty_count: 0,
            file_badges: HashMap::new(),
            dir_badges: HashMap::new(),
            fetched_at: None,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ImportHit {
    pub importer: String,
    pub line: usize,
    pub statement: String,
    pub target: String,
}

static CACHE: LazyLock<Mutex<HashMap<String, GitStatusInfo>>> =
    LazyLock::new(|| Mutex::new(HashMap::new()));
const CACHE_TTL_SECS: f64 = 2.0;

fn which_git() -> bool {
    let Some(path_var) = std::env::var_os("PATH") else {
        return false;
    };
    std::env::split_paths(&path_var).any(|d| d.join("git").is_file())
}

fn normpath(path: &Path) -> PathBuf {
    let mut stack: Vec<Component> = Vec::new();
    for comp in path.components() {
        match comp {
            Component::CurDir => {}
            Component::ParentDir => {
                if matches!(stack.last(), Some(Component::Normal(_))) {
                    stack.pop();
                } else {
                    stack.push(comp);
                }
            }
            _ => stack.push(comp),
        }
    }
    stack.iter().collect()
}

pub fn find_repo_root(path: &Path) -> Option<PathBuf> {
    let mut cur = if path.is_absolute() {
        path.to_path_buf()
    } else {
        std::env::current_dir().ok()?.join(path)
    };
    if cur.is_file() {
        cur = cur.parent()?.to_path_buf();
    }
    loop {
        if cur.join(".git").exists() {
            return Some(cur);
        }
        match cur.parent() {
            Some(p) if p != cur => cur = p.to_path_buf(),
            _ => return None,
        }
    }
}

fn short_badge(xy: &str) -> &'static str {
    if xy == "??" {
        return "?";
    }
    if xy.contains('U') || xy == "AA" || xy == "DD" {
        return "U";
    }
    let bytes = xy.as_bytes();
    let x = bytes.first().copied().unwrap_or(b' ');
    let y = bytes.get(1).copied().unwrap_or(b' ');
    if x == b'A' || y == b'A' {
        return "A";
    }
    if x == b'R' || y == b'R' {
        return "R";
    }
    if x == b'D' || y == b'D' {
        return "D";
    }
    if x == b'M' || y == b'M' {
        return "M";
    }
    "M"
}

/// Return Git branch & status badges for `path` (safe to call from worker threads).
pub fn inspect_git(path: &Path, force: bool) -> GitStatusInfo {
    if path.as_os_str().is_empty() || !which_git() {
        return GitStatusInfo::default();
    }
    let Some(root_pb) = find_repo_root(path) else {
        return GitStatusInfo::default();
    };
    let root = root_pb.display().to_string();

    {
        let cache = CACHE.lock().unwrap();
        if let Some(cached) = cache.get(&root) {
            if !force
                && cached
                    .fetched_at
                    .is_some_and(|t| t.elapsed().as_secs_f64() < CACHE_TTL_SECS)
            {
                return cached.clone();
            }
        }
    }

    let mut branch = match Command::new("git")
        .args(["-C", &root, "rev-parse", "--abbrev-ref", "HEAD"])
        .output()
    {
        Ok(out) if out.status.success() => String::from_utf8_lossy(&out.stdout).trim().to_string(),
        Ok(_) => String::new(),
        Err(_) => return GitStatusInfo::default(),
    };

    if branch == "HEAD" {
        if let Ok(sha) = Command::new("git")
            .args(["-C", &root, "rev-parse", "--short", "HEAD"])
            .output()
        {
            let s = String::from_utf8_lossy(&sha.stdout).trim().to_string();
            branch = if s.is_empty() { "detached".into() } else { s };
        }
    }

    let mut file_badges = HashMap::new();
    let mut dir_badges: HashMap<String, String> = HashMap::new();
    let mut dirty = 0usize;

    if let Ok(st) = Command::new("git")
        .args(["-C", &root, "status", "--porcelain=v1", "-z"])
        .output()
    {
        if st.status.success() {
            let tokens: Vec<&[u8]> = st.stdout.split(|&b| b == 0).collect();
            let mut i = 0;
            while i < tokens.len() {
                let entry = String::from_utf8_lossy(tokens[i]);
                i += 1;
                if entry.len() < 4 {
                    continue;
                }
                let xy = &entry[..2];
                let rel = &entry[3..];
                if (xy.starts_with('R') || xy.starts_with('C')) && i < tokens.len() {
                    i += 1;
                }
                let badge = short_badge(xy);
                let abs_p = normpath(&root_pb.join(rel));
                let abs_str = abs_p.display().to_string();
                file_badges.insert(abs_str, badge.to_string());
                dirty += 1;

                let mut d_opt = abs_p.parent();
                while let Some(d) = d_opt {
                    if d != root_pb && !d.starts_with(&root_pb) {
                        break;
                    }
                    let d_str = d.display().to_string();
                    let replace = match dir_badges.get(&d_str) {
                        None => true,
                        Some(prev) => (badge == "U" || badge == "M") && prev == "?",
                    };
                    if replace {
                        dir_badges.insert(d_str, badge.to_string());
                    }
                    if d == root_pb {
                        break;
                    }
                    d_opt = d.parent();
                }
            }
        }
    }

    let info = GitStatusInfo {
        root: root.clone(),
        branch,
        dirty_count: dirty,
        file_badges,
        dir_badges,
        fetched_at: Some(Instant::now()),
    };
    CACHE.lock().unwrap().insert(root, info.clone());
    info
}

pub fn invalidate_git(path: &Path) {
    if let Some(root) = find_repo_root(path) {
        CACHE.lock().unwrap().remove(&root.display().to_string());
    }
}

// =========================================================================== Import Radar

fn code_ext(path: &Path) -> Option<String> {
    let ext = path.extension()?.to_string_lossy().to_lowercase();
    let dotted = format!(".{}", ext);
    CODE_EXTS.contains(&dotted.as_str()).then_some(dotted)
}

fn project_root_for(paths: &[PathBuf]) -> Option<PathBuf> {
    let first = paths.first()?;
    let abs = if first.is_absolute() {
        first.clone()
    } else {
        std::env::current_dir().ok()?.join(first)
    };
    if let Some(git_root) = find_repo_root(&abs) {
        return Some(git_root);
    }
    let mut cur = if abs.is_dir() {
        abs.clone()
    } else {
        abs.parent()?.to_path_buf()
    };
    let markers = [
        "pyproject.toml",
        "setup.py",
        "package.json",
        "Cargo.toml",
        "go.mod",
    ];
    loop {
        if markers.iter().any(|m| cur.join(m).exists()) {
            return Some(cur);
        }
        match cur.parent() {
            Some(p) if p != cur => cur = p.to_path_buf(),
            _ => break,
        }
    }
    abs.parent().map(Path::to_path_buf)
}

fn is_word_boundary_byte(b: Option<u8>) -> bool {
    !matches!(b, Some(c) if c.is_ascii_alphanumeric() || c == b'_')
}

fn contains_word(haystack: &str, needle: &str) -> bool {
    let hb = haystack.as_bytes();
    let nb = needle.as_bytes();
    if nb.is_empty() || hb.len() < nb.len() {
        return false;
    }
    for (idx, win) in hb.windows(nb.len()).enumerate() {
        if win == nb {
            let left = idx.checked_sub(1).map(|i| hb[i]);
            let right = hb.get(idx + nb.len()).copied();
            if is_word_boundary_byte(left) && is_word_boundary_byte(right) {
                return true;
            }
        }
    }
    false
}

enum TargetMatcher {
    Python {
        candidates: Vec<String>,
        parent_mod: Option<String>,
        stem: String,
    },
    Js {
        stem: String,
    },
    Rust {
        stem: String,
    },
    C {
        filename: String,
    },
}

impl TargetMatcher {
    fn from_path(target_path: &Path, root: &Path) -> Option<Self> {
        let ext = code_ext(target_path)?;
        let name = target_path.file_name()?.to_string_lossy().into_owned();
        let stem = target_path.file_stem()?.to_string_lossy().into_owned();
        let rel = target_path
            .strip_prefix(root)
            .unwrap_or(target_path)
            .to_string_lossy()
            .replace('\\', "/");
        let rel_no_ext = rel.strip_suffix(&ext).unwrap_or(&rel);

        match ext.as_str() {
            ".py" | ".pyi" => {
                let mut mod_dots = rel_no_ext.replace('/', ".");
                if let Some(stripped) = mod_dots.strip_suffix(".__init__") {
                    mod_dots = stripped.to_string();
                }
                let parts: Vec<&str> = mod_dots.split('.').filter(|p| !p.is_empty()).collect();
                let mut cands = HashSet::new();
                cands.insert(stem.clone());
                cands.insert(mod_dots.clone());
                if parts.len() >= 2 {
                    cands.insert(format!("{}.{}", parts[parts.len() - 2], parts[parts.len() - 1]));
                }
                let mut candidates: Vec<String> = cands
                    .into_iter()
                    .filter(|c| !c.is_empty() && c != "__init__")
                    .collect();
                candidates.sort_by_key(|c| std::cmp::Reverse(c.len()));
                let parent_mod = (parts.len() >= 2).then(|| parts[..parts.len() - 1].join("."));
                Some(Self::Python {
                    candidates,
                    parent_mod,
                    stem,
                })
            }
            ".js" | ".jsx" | ".mjs" | ".cjs" | ".ts" | ".tsx" => Some(Self::Js { stem }),
            ".rs" => Some(Self::Rust { stem }),
            ".c" | ".h" | ".cpp" | ".hpp" | ".cc" | ".hh" => {
                Some(Self::C { filename: name })
            }
            _ => None,
        }
    }

    fn matches(&self, line: &str) -> bool {
        let trimmed = line.trim_start();
        match self {
            Self::Python {
                candidates,
                parent_mod,
                stem,
            } => {
                for cand in candidates {
                    if let Some(rest) = trimmed.strip_prefix("from ") {
                        let rest = rest.trim_start();
                        if let Some(after) = rest.strip_prefix(cand.as_str()) {
                            if after.starts_with('.') || after.starts_with(" import") {
                                return true;
                            }
                        }
                    }
                    if let Some(rest) = trimmed.strip_prefix("import ") {
                        if contains_word(rest, cand) {
                            return true;
                        }
                    }
                }
                if let Some(pm) = parent_mod {
                    if let Some(rest) = trimmed.strip_prefix("from ") {
                        if let Some(after) = rest.trim_start().strip_prefix(pm.as_str()) {
                            if let Some(imp) = after.trim_start().strip_prefix("import ") {
                                return contains_word(imp, stem);
                            }
                        }
                    }
                }
                false
            }
            Self::Js { stem } => {
                let needle = format!("/{}", stem);
                (trimmed.contains("from ") || trimmed.contains("require("))
                    && (line.contains(&format!("{}\'", needle))
                        || line.contains(&format!("{}\"", needle))
                        || line.contains(&format!("{}.", needle)))
            }
            Self::Rust { stem } => {
                let rest = trimmed.strip_prefix("pub ").unwrap_or(trimmed).trim_start();
                if let Some(after_mod) = rest.strip_prefix("mod ") {
                    return contains_word(after_mod, stem);
                }
                if let Some(after_use) = rest.strip_prefix("use ") {
                    if after_use.starts_with("crate::")
                        || after_use.starts_with("super::")
                        || after_use.starts_with("self::")
                    {
                        return contains_word(after_use, stem);
                    }
                }
                false
            }
            Self::C { filename } => {
                if let Some(after_hash) = trimmed.strip_prefix('#') {
                    let after_hash = after_hash.trim_start();
                    if after_hash.starts_with("include") {
                        return line.contains(&format!("/{}\"", filename))
                            || line.contains(&format!("/{}<", filename))
                            || line.contains(&format!("\"{}\"", filename))
                            || line.contains(&format!("<{}>", filename));
                    }
                }
                false
            }
        }
    }
}

/// Scan the project around `paths` and return files that import any of those code files.
pub fn find_importers(
    paths: &[PathBuf],
    max_files: usize,
    max_hits: usize,
) -> Vec<ImportHit> {
    let code_targets: Vec<PathBuf> = paths
        .iter()
        .filter(|p| code_ext(p).is_some())
        .map(|p| {
            if p.is_absolute() {
                p.clone()
            } else {
                std::env::current_dir().unwrap_or_default().join(p)
            }
        })
        .collect();
    if code_targets.is_empty() {
        return Vec::new();
    }
    let Some(root) = project_root_for(&code_targets) else {
        return Vec::new();
    };
    if !root.is_dir() {
        return Vec::new();
    }

    let matchers: Vec<(String, TargetMatcher)> = code_targets
        .iter()
        .filter_map(|t| {
            TargetMatcher::from_path(t, &root).map(|m| (t.display().to_string(), m))
        })
        .collect();
    if matchers.is_empty() {
        return Vec::new();
    }

    let target_set: HashSet<PathBuf> = code_targets.into_iter().collect();
    let mut hits = Vec::new();
    let mut scanned = 0usize;
    let mut stack = vec![root];

    while let Some(dir) = stack.pop() {
        let Ok(entries) = fs::read_dir(&dir) else {
            continue;
        };
        for entry in entries.flatten() {
            let p = entry.path();
            let fname = entry.file_name().to_string_lossy().into_owned();
            if p.is_dir() {
                if !fname.starts_with('.') && !SKIP_DIRS.contains(&fname.as_str()) {
                    stack.push(p);
                }
                continue;
            }
            if code_ext(&p).is_none() || target_set.contains(&p) {
                continue;
            }
            scanned += 1;
            if scanned > max_files {
                return hits;
            }
            if fs::metadata(&p).is_ok_and(|m| m.len() > 512 * 1024) {
                continue;
            }
            let Ok(content) = fs::read_to_string(&p) else {
                continue;
            };
            let importer_str = p.display().to_string();
            for (idx, line) in content.lines().enumerate() {
                for (target_path, matcher) in &matchers {
                    if matcher.matches(line) {
                        let stmt: String = line.trim().chars().take(120).collect();
                        hits.push(ImportHit {
                            importer: importer_str.clone(),
                            line: idx + 1,
                            statement: stmt,
                            target: target_path.clone(),
                        });
                        if hits.len() >= max_hits {
                            return hits;
                        }
                        break;
                    }
                }
            }
        }
    }
    hits
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_git_inspect_current_repo() {
        let cwd = std::env::current_dir().unwrap();
        let info = inspect_git(&cwd, true);
        assert!(!info.root.is_empty());
        assert!(!info.branch.is_empty());
    }

    #[test]
    fn test_find_importers_rust() {
        let tmp = tempfile::tempdir().unwrap();
        fs::write(tmp.path().join("Cargo.toml"), "[package]\nname=\"x\"\n").unwrap();
        let mod_a = tmp.path().join("alpha.rs");
        let mod_b = tmp.path().join("beta.rs");
        fs::write(&mod_a, "pub fn hi() {}\n").unwrap();
        fs::write(&mod_b, "use crate::alpha::hi;\n").unwrap();

        let hits = find_importers(&[mod_a], 100, 10);
        assert_eq!(hits.len(), 1);
        assert_eq!(hits[0].line, 1);
    }
}
