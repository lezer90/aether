//! In-app updates from GitHub Releases.
//!
//! How Aether was installed decides how it updates:
//! * `managed` - installed by `scripts/install.sh` into `~/.local/share/aether`.
//! * `git`     - running from a git clone: `git pull --ff-only`.
//! * `package` - installed by pacman/AUR: the app only tells you a new version exists.

use crate::{GITHUB_REPO, VERSION};
use flate2::read::GzDecoder;
use reqwest::blocking::Client;
use serde_json::Value;
use std::collections::HashSet;
use std::fmt;
use std::fs::{self, File};
use std::io::{Read, Write};
use std::os::unix::fs::symlink;
use std::path::{Component, Path, PathBuf};
use std::process::Command;
use std::time::Duration;
use tar::Archive as TarArchive;
use tempfile::TempDir;

pub const API_TEMPLATE: &str = "https://api.github.com/repos/{repo}/releases/latest";

pub fn user_agent() -> String {
    format!("Aether/{} (+https://github.com/{})", VERSION, GITHUB_REPO)
}

pub fn install_home() -> PathBuf {
    let base = std::env::var("XDG_DATA_HOME")
        .ok()
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| {
            let home = std::env::var("HOME").unwrap_or_else(|_| "/".to_string());
            format!("{}/.local/share", home.trim_end_matches('/'))
        });
    PathBuf::from(base).join("aether")
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct UpdateError(pub String);

impl fmt::Display for UpdateError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for UpdateError {}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Release {
    pub version: String,
    pub tag: String,
    pub name: String,
    pub notes: String,
    pub url: String,
    pub tarball_url: Option<String>,
    pub checksums_url: Option<String>,
    pub published: String,
}

/// `'v2.1.0' -> (2, 1, 0, 1, "")`; pre-releases (`'2.1.0-rc1'`) sort before the final release.
pub fn parse_version(v: &str) -> (u64, u64, u64, u8, String) {
    let s = v.trim().trim_start_matches(['v', 'V']);
    let mut digits = [0u64; 3];
    let mut idx = 0;
    let mut rest_start = s.len();

    let bytes = s.as_bytes();
    let mut i = 0;
    while i < bytes.len() && idx < 3 {
        let start = i;
        while i < bytes.len() && bytes[i].is_ascii_digit() {
            i += 1;
        }
        if i == start {
            if idx == 0 {
                return (0, 0, 0, 0, String::new());
            }
            rest_start = start;
            break;
        }
        digits[idx] = s[start..i].parse::<u64>().unwrap_or(0);
        idx += 1;
        rest_start = i;
        if i < bytes.len() && bytes[i] == b'.' && idx < 3 {
            i += 1;
            rest_start = i;
        } else {
            break;
        }
    }
    let rest = s[rest_start..]
        .trim_start_matches(['-', '.', '+'])
        .to_string();
    let final_flag = if !rest.is_empty() && !rest.starts_with("post") {
        0
    } else {
        1
    };
    (digits[0], digits[1], digits[2], final_flag, rest)
}

pub fn is_newer(remote: &str, local: &str) -> bool {
    parse_version(remote) > parse_version(local)
}

pub fn repo_configured() -> bool {
    !GITHUB_REPO.is_empty() && !GITHUB_REPO.to_lowercase().contains("your-github-username")
}

fn http_get(url: &str, timeout_secs: u64, accept: &str) -> Result<Vec<u8>, UpdateError> {
    let client = Client::builder()
        .timeout(Duration::from_secs(timeout_secs))
        .user_agent(user_agent())
        .build()
        .map_err(|e| UpdateError(format!("Cannot reach GitHub ({})", e)))?;
    let resp = client
        .get(url)
        .header("Accept", accept)
        .send()
        .map_err(|e| UpdateError(format!("Cannot reach GitHub ({})", e)))?;
    let status = resp.status().as_u16();
    if status == 404 {
        return Err(UpdateError("No published release found on GitHub yet.".into()));
    }
    if status == 403 {
        return Err(UpdateError("GitHub rate limit reached; try again later.".into()));
    }
    if !resp.status().is_success() {
        return Err(UpdateError(format!("GitHub returned HTTP {}", status)));
    }
    resp.bytes()
        .map(|b| b.to_vec())
        .map_err(|e| UpdateError(format!("Cannot reach GitHub ({})", e)))
}

pub fn check_latest(timeout_secs: u64) -> Result<Release, UpdateError> {
    if !repo_configured() {
        return Err(UpdateError(
            "Updates are not configured: set GITHUB_REPO in src/lib.rs".into(),
        ));
    }
    let url = API_TEMPLATE.replace("{repo}", GITHUB_REPO);
    let body = http_get(&url, timeout_secs, "application/vnd.github+json")?;
    let data: Value =
        serde_json::from_slice(&body).map_err(|e| UpdateError(format!("Invalid JSON: {}", e)))?;

    let tag = data
        .get("tag_name")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string();
    let version = tag.trim_start_matches(['v', 'V']).to_string();
    let mut tarball = None;
    let mut checksums = None;
    if let Some(assets) = data.get("assets").and_then(|v| v.as_array()) {
        for asset in assets {
            let name = asset.get("name").and_then(|v| v.as_str()).unwrap_or("");
            let dl = asset
                .get("browser_download_url")
                .and_then(|v| v.as_str())
                .map(String::from);
            if name == format!("aether-{}.tar.gz", version) {
                tarball = dl;
            } else if name == "SHA256SUMS" {
                checksums = dl;
            }
        }
    }

    let name = data
        .get("name")
        .and_then(|v| v.as_str())
        .filter(|s| !s.is_empty())
        .unwrap_or(&tag)
        .to_string();
    let notes = data
        .get("body")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string();
    let html_url = data
        .get("html_url")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string();
    let published: String = data
        .get("published_at")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .chars()
        .take(10)
        .collect();

    Ok(Release {
        version,
        tag,
        name,
        notes,
        url: html_url,
        tarball_url: tarball,
        checksums_url: checksums,
        published,
    })
}

// =========================================================================== install detection

pub fn install_type(root: &Path) -> &'static str {
    let marker = root.join(".aether-install");
    if marker.exists() {
        return "managed";
    }
    if root.join(".git").is_dir() {
        return "git";
    }
    let s = root.to_string_lossy();
    if s.starts_with("/usr/") || s.starts_with("/opt/") {
        return "package";
    }
    "unknown"
}

pub fn describe_install(kind: &str) -> &'static str {
    match kind {
        "managed" => "Installed with install.sh - updates are installed automatically.",
        "git" => "Running from a git checkout - updates use git pull.",
        "package" => "Installed by your package manager - update with pacman / your AUR helper.",
        _ => "Unknown install type - download the new release manually.",
    }
}

// =========================================================================== SHA-256 & apply

fn sha256_file(path: &Path) -> Result<String, UpdateError> {
    const K: [u32; 64] = [
        0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4,
        0xab1c5ed5, 0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe,
        0x9bdc06a7, 0xc19bf174, 0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f,
        0x4a7484aa, 0x5cb0a9dc, 0x76f988da, 0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7,
        0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967, 0x27b70a85, 0x2e1b2138, 0x4d2c6dfc,
        0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85, 0xa2bfe8a1, 0xa81a664b,
        0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070, 0x19a4c116,
        0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
        0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7,
        0xc67178f2,
    ];
    let mut h: [u32; 8] = [
        0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab,
        0x5be0cd19,
    ];
    let mut data = fs::read(path).map_err(|e| UpdateError(e.to_string()))?;
    let bit_len = (data.len() as u64) * 8;
    data.push(0x80);
    while (data.len() % 64) != 56 {
        data.push(0);
    }
    data.extend_from_slice(&bit_len.to_be_bytes());

    for chunk in data.chunks_exact(64) {
        let mut w = [0u32; 64];
        for (i, word) in chunk.chunks_exact(4).enumerate() {
            w[i] = u32::from_be_bytes([word[0], word[1], word[2], word[3]]);
        }
        for i in 16..64 {
            let s0 = w[i - 15].rotate_right(7) ^ w[i - 15].rotate_right(18) ^ (w[i - 15] >> 3);
            let s1 = w[i - 2].rotate_right(17) ^ w[i - 2].rotate_right(19) ^ (w[i - 2] >> 10);
            w[i] = w[i - 16]
                .wrapping_add(s0)
                .wrapping_add(w[i - 7])
                .wrapping_add(s1);
        }
        let [mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut hh] = h;
        for i in 0..64 {
            let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);
            let ch = (e & f) ^ ((!e) & g);
            let t1 = hh
                .wrapping_add(s1)
                .wrapping_add(ch)
                .wrapping_add(K[i])
                .wrapping_add(w[i]);
            let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);
            let maj = (a & b) ^ (a & c) ^ (b & c);
            let t2 = s0.wrapping_add(maj);
            hh = g;
            g = f;
            f = e;
            e = d.wrapping_add(t1);
            d = c;
            c = b;
            b = a;
            a = t1.wrapping_add(t2);
        }
        for (hv, add) in h.iter_mut().zip([a, b, c, d, e, f, g, hh]) {
            *hv = hv.wrapping_add(add);
        }
    }
    Ok(h.iter().map(|v| format!("{:08x}", v)).collect())
}

fn verify(path: &Path, checksums: &[u8], name: &str) -> Result<(), UpdateError> {
    let text = String::from_utf8_lossy(checksums);
    let mut want = None;
    for line in text.lines() {
        let parts: Vec<&str> = line.split_whitespace().collect();
        if parts.len() == 2 && parts[1].trim_start_matches('*') == name {
            want = Some(parts[0].to_lowercase());
        }
    }
    let Some(want) = want else {
        return Err(UpdateError(format!("{} is not listed in SHA256SUMS", name)));
    };
    if sha256_file(path)? != want {
        return Err(UpdateError(
            "Checksum mismatch - the download is corrupted or was tampered with. Nothing was changed."
                .into(),
        ));
    }
    Ok(())
}

fn download(
    url: &str,
    dest: &Path,
    progress: Option<&dyn Fn(u64, u64)>,
) -> Result<(), UpdateError> {
    let client = Client::builder()
        .timeout(Duration::from_secs(60))
        .user_agent(user_agent())
        .build()
        .map_err(|e| UpdateError(format!("Download failed: {}", e)))?;
    let mut resp = client
        .get(url)
        .header("Accept", "application/octet-stream")
        .send()
        .map_err(|e| UpdateError(format!("Download failed: {}", e)))?;
    if !resp.status().is_success() {
        return Err(UpdateError(format!(
            "Download failed: HTTP {}",
            resp.status()
        )));
    }
    let total = resp.content_length().unwrap_or(0);
    let mut out = File::create(dest).map_err(|e| UpdateError(format!("Download failed: {}", e)))?;
    let mut buf = vec![0u8; 1 << 16];
    let mut done = 0u64;
    loop {
        let n = resp
            .read(&mut buf)
            .map_err(|e| UpdateError(format!("Download failed: {}", e)))?;
        if n == 0 {
            break;
        }
        out.write_all(&buf[..n])
            .map_err(|e| UpdateError(format!("Download failed: {}", e)))?;
        done += n as u64;
        if let Some(cb) = progress {
            cb(done, total);
        }
    }
    Ok(())
}

fn safe_extract(tar_path: &Path, dest: &Path) -> Result<PathBuf, UpdateError> {
    let file = File::open(tar_path).map_err(|e| UpdateError(e.to_string()))?;
    let gz = GzDecoder::new(file);
    let mut tf = TarArchive::new(gz);
    for entry_res in tf.entries().map_err(|e| UpdateError(e.to_string()))? {
        let mut entry = entry_res.map_err(|e| UpdateError(e.to_string()))?;
        let path = entry
            .path()
            .map_err(|e| UpdateError(e.to_string()))?
            .into_owned();
        if path.is_absolute()
            || path.components().any(|c| matches!(c, Component::ParentDir))
            || entry.header().entry_type().is_block_special()
            || entry.header().entry_type().is_character_special()
        {
            return Err(UpdateError(format!(
                "Unsafe path in update archive: {}",
                path.display()
            )));
        }
        let target = dest.join(&path);
        if let Some(p) = target.parent() {
            fs::create_dir_all(p).map_err(|e| UpdateError(e.to_string()))?;
        }
        entry
            .unpack(&target)
            .map_err(|e| UpdateError(e.to_string()))?;
    }

    let entries: Vec<PathBuf> = fs::read_dir(dest)
        .map_err(|e| UpdateError(e.to_string()))?
        .flatten()
        .map(|e| e.path())
        .collect();
    if entries.len() == 1 && entries[0].is_dir() {
        return Ok(entries[0].clone());
    }
    Ok(dest.to_path_buf())
}

pub fn apply_managed(
    rel: &Release,
    progress: Option<&dyn Fn(&str, f64)>,
) -> Result<PathBuf, UpdateError> {
    let (Some(tar_url), Some(cs_url)) = (&rel.tarball_url, &rel.checksums_url) else {
        return Err(UpdateError(
            "This release has no aether-<version>.tar.gz / SHA256SUMS assets.".into(),
        ));
    };
    let home = install_home();
    let versions = home.join("versions");
    let current = home.join("current");
    fs::create_dir_all(&versions).map_err(|e| UpdateError(e.to_string()))?;
    let target = versions.join(&rel.version);

    let report = |s: &str, f: f64| {
        if let Some(cb) = progress {
            cb(s, f);
        }
    };

    let tmp = TempDir::with_prefix_in("aether-update-", &home)
        .map_err(|e| UpdateError(e.to_string()))?;
    let tar_name = format!("aether-{}.tar.gz", rel.version);
    let tar_path = tmp.path().join(&tar_name);

    report("Downloading…", 0.0);
    download(
        tar_url,
        &tar_path,
        Some(&|d, t| report("Downloading…", if t > 0 { d as f64 / t as f64 } else { 0.0 })),
    )?;
    report("Verifying…", 0.9);
    let cs_bytes = http_get(cs_url, 15, "application/octet-stream")?;
    verify(&tar_path, &cs_bytes, &tar_name)?;

    let unpack = tmp.path().join("unpack");
    fs::create_dir_all(&unpack).map_err(|e| UpdateError(e.to_string()))?;
    let src = safe_extract(&tar_path, &unpack)?;
    fs::write(src.join(".aether-install"), "managed\n").map_err(|e| UpdateError(e.to_string()))?;
    if target.exists() {
        let _ = fs::remove_dir_all(&target);
    }
    fs::rename(&src, &target).map_err(|e| UpdateError(e.to_string()))?;

    let previous = fs::canonicalize(&current).ok();
    let tmp_link = home.join("current.new");
    let _ = fs::remove_file(&tmp_link);
    symlink(Path::new("versions").join(&rel.version), &tmp_link)
        .map_err(|e| UpdateError(e.to_string()))?;
    fs::rename(&tmp_link, &current).map_err(|e| UpdateError(e.to_string()))?;

    if let Some(ref prev) = previous {
        if prev != &target {
            let _ = fs::write(home.join("previous"), prev.to_string_lossy().as_bytes());
        }
    }
    let mut keep = HashSet::new();
    if let Ok(c) = fs::canonicalize(&target) {
        keep.insert(c);
    }
    if let Some(p) = previous {
        keep.insert(p);
    }
    prune(&versions, &keep);
    report("Done", 1.0);
    Ok(target)
}

fn prune(versions: &Path, keep: &HashSet<PathBuf>) {
    if let Ok(entries) = fs::read_dir(versions) {
        for entry in entries.flatten() {
            let p = fs::canonicalize(entry.path()).unwrap_or_else(|_| entry.path());
            if !keep.contains(&p) {
                let _ = fs::remove_dir_all(p);
            }
        }
    }
}

pub fn rollback() -> Result<PathBuf, UpdateError> {
    let home = install_home();
    let prev_file = home.join("previous");
    let prev_str = fs::read_to_string(&prev_file)
        .map_err(|_| UpdateError("No previous version to roll back to".into()))?;
    let previous = PathBuf::from(prev_str.trim());
    if !previous.is_dir() {
        return Err(UpdateError("The previous version was removed".into()));
    }
    let current = home.join("current");
    let tmp_link = home.join("current.new");
    let _ = fs::remove_file(&tmp_link);
    let rel = previous.strip_prefix(&home).unwrap_or(&previous);
    symlink(rel, &tmp_link).map_err(|e| UpdateError(e.to_string()))?;
    fs::rename(&tmp_link, &current).map_err(|e| UpdateError(e.to_string()))?;
    let _ = fs::remove_file(&prev_file);
    Ok(previous)
}

pub fn apply_git(root: &Path) -> Result<String, UpdateError> {
    let status = Command::new("git")
        .args([
            "-C",
            &root.to_string_lossy(),
            "status",
            "--porcelain",
            "--untracked-files=no",
        ])
        .output()
        .map_err(|_| UpdateError("git is not installed".into()))?;
    if !String::from_utf8_lossy(&status.stdout).trim().is_empty() {
        return Err(UpdateError(
            "You have local changes in the git checkout; commit or stash them first.".into(),
        ));
    }
    let proc = Command::new("git")
        .args(["-C", &root.to_string_lossy(), "pull", "--ff-only"])
        .output()
        .map_err(|e| UpdateError(e.to_string()))?;
    if !proc.status.success() {
        let err = String::from_utf8_lossy(&proc.stderr);
        let out = String::from_utf8_lossy(&proc.stdout);
        let msg = if !err.trim().is_empty() {
            err.trim()
        } else {
            out.trim()
        };
        return Err(UpdateError(if msg.is_empty() {
            "git pull failed".into()
        } else {
            msg.to_string()
        }));
    }
    let out = String::from_utf8_lossy(&proc.stdout);
    Ok(out
        .trim()
        .lines()
        .last()
        .unwrap_or("Already up to date.")
        .to_string())
}

pub fn apply(
    rel: &Release,
    root: &Path,
    progress: Option<&dyn Fn(&str, f64)>,
) -> Result<String, UpdateError> {
    match install_type(root) {
        "managed" => {
            apply_managed(rel, progress)?;
            Ok(format!("Aether {} installed. Restart to use it.", rel.version))
        }
        "git" => {
            let msg = apply_git(root)?;
            Ok(format!("{} - restart Aether to use the new version.", msg))
        }
        "package" => Err(UpdateError(
            "Aether was installed by your package manager. Update it with: yay -Syu aether".into(),
        )),
        _ => Err(UpdateError(format!("Download it from {}", rel.url))),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_version_comparison_and_sha256() {
        assert!(is_newer("v2.1.0", "2.0.0"));
        assert!(is_newer("2.1.0", "2.1.0-rc1"));
        assert!(!is_newer("2.0.0", "2.0.0"));

        let tmp = tempfile::tempdir().unwrap();
        let f = tmp.path().join("abc.txt");
        fs::write(&f, b"abc").unwrap();
        assert_eq!(
            sha256_file(&f).unwrap(),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        );
    }
}
