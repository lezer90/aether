//! Ephemeral Bubblewrap (`bwrap`) / overlayfs "Detonate" sandbox launcher.

use std::fmt;
use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use tempfile::TempDir;

pub const SCRIPT_EXTS: &[&str] = &[
    ".sh", ".bash", ".zsh", ".fish", ".py", ".js", ".mjs", ".rb", ".pl", ".lua",
];
pub const APPIMAGE_EXTS: &[&str] = &[".appimage"];

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SandboxError(pub String);

impl fmt::Display for SandboxError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for SandboxError {}

pub struct SandboxRun {
    pub argv: Vec<String>,
    pub workdir: PathBuf,
    _tempdir: Option<TempDir>,
}

impl SandboxRun {
    pub fn cleanup(&mut self) {
        if let Some(td) = self._tempdir.take() {
            let _ = td.close();
        } else if self.workdir.exists() {
            let _ = fs::remove_dir_all(&self.workdir);
        }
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

pub fn bwrap_available() -> bool {
    which("bwrap").is_some()
}

fn bwrap_supports_tmp_overlay() -> bool {
    if !bwrap_available() {
        return false;
    }
    Command::new("bwrap")
        .arg("--help")
        .output()
        .map(|out| String::from_utf8_lossy(&out.stdout).contains("--tmp-overlay"))
        .unwrap_or(false)
}

pub fn is_detonatable(path: &Path) -> bool {
    if path.as_os_str().is_empty() || path.is_dir() {
        return false;
    }
    let low = path.to_string_lossy().to_lowercase();
    if APPIMAGE_EXTS.iter().any(|e| low.ends_with(e))
        || SCRIPT_EXTS.iter().any(|e| low.ends_with(e))
    {
        return true;
    }
    fs::metadata(path)
        .map(|m| (m.permissions().mode() & 0o111) != 0)
        .unwrap_or(false)
}

fn interpreter_for(path: &str) -> Vec<String> {
    let low = path.to_lowercase();
    if low.ends_with(".sh") || low.ends_with(".bash") {
        let sh = if which("bash").is_some() {
            "/bin/bash"
        } else {
            "/bin/sh"
        };
        return vec![sh.to_string(), path.to_string()];
    }
    if low.ends_with(".py") {
        return vec!["python3".to_string(), path.to_string()];
    }
    if (low.ends_with(".js") || low.ends_with(".mjs")) && which("node").is_some() {
        return vec!["node".to_string(), path.to_string()];
    }
    if low.ends_with(".rb") && which("ruby").is_some() {
        return vec!["ruby".to_string(), path.to_string()];
    }
    vec![path.to_string()]
}

/// Build an isolated ephemeral `bwrap` command for `target_path`.
pub fn build_bwrap_command(
    target_path: &Path,
    allow_network: bool,
    allow_gui: bool,
    use_tmp_overlay: Option<bool>,
) -> Result<SandboxRun, SandboxError> {
    let bwrap = which("bwrap")
        .ok_or_else(|| SandboxError("Bubblewrap (bwrap) is not installed.".to_string()))?;

    let abs_target = if target_path.is_absolute() {
        target_path.to_path_buf()
    } else {
        std::env::current_dir()
            .unwrap_or_default()
            .join(target_path)
    };
    if !abs_target.is_file() {
        return Err(SandboxError(format!(
            "Target file does not exist: {}",
            abs_target.display()
        )));
    }

    let parent = abs_target.parent().unwrap_or_else(|| Path::new("/"));
    let name = abs_target
        .file_name()
        .map(|s| s.to_string_lossy().into_owned())
        .unwrap_or_else(|| "target".to_string());

    let tempdir = TempDir::with_prefix("aether-detonate-")
        .map_err(|e| SandboxError(e.to_string()))?;
    let ephemeral_dir = tempdir.path().to_path_buf();

    let overlay_ok = use_tmp_overlay.unwrap_or_else(bwrap_supports_tmp_overlay);
    let sandbox_target = format!("/sandbox/{}", name);

    let mut cmd: Vec<String> = vec![
        bwrap.display().to_string(),
        "--die-with-parent".to_string(),
        "--new-session".to_string(),
        "--unshare-pid".to_string(),
        "--unshare-ipc".to_string(),
        "--unshare-uts".to_string(),
    ];
    if !allow_network {
        cmd.push("--unshare-net".to_string());
    }

    for sysdir in ["/usr", "/lib", "/lib64", "/bin", "/sbin"] {
        if Path::new(sysdir).exists() {
            cmd.extend(["--ro-bind".into(), sysdir.into(), sysdir.into()]);
        }
    }
    for ro_opt in ["/etc", "/opt"] {
        if Path::new(ro_opt).exists() {
            cmd.extend(["--ro-bind-try".into(), ro_opt.into(), ro_opt.into()]);
        }
    }

    cmd.extend([
        "--dev".into(),
        "/dev".into(),
        "--proc".into(),
        "/proc".into(),
        "--tmpfs".into(),
        "/tmp".into(),
        "--tmpfs".into(),
        "/run".into(),
        "--tmpfs".into(),
        "/home/sandbox".into(),
        "--setenv".into(),
        "HOME".into(),
        "/home/sandbox".into(),
        "--setenv".into(),
        "XDG_CONFIG_HOME".into(),
        "/home/sandbox/.config".into(),
        "--setenv".into(),
        "XDG_DATA_HOME".into(),
        "/home/sandbox/.local/share".into(),
        "--setenv".into(),
        "XDG_CACHE_HOME".into(),
        "/home/sandbox/.cache".into(),
        "--setenv".into(),
        "APPIMAGE_EXTRACT_AND_RUN".into(),
        "1".into(),
    ]);

    if allow_gui {
        if let (Ok(runtime), Ok(wayland_disp)) = (
            std::env::var("XDG_RUNTIME_DIR"),
            std::env::var("WAYLAND_DISPLAY"),
        ) {
            if !runtime.is_empty() && !wayland_disp.is_empty() {
                let sock = Path::new(&runtime).join(&wayland_disp);
                if sock.exists() {
                    cmd.extend([
                        "--dir".into(),
                        "/run/sandbox-xdg".into(),
                        "--ro-bind-try".into(),
                        sock.display().to_string(),
                        format!("/run/sandbox-xdg/{}", wayland_disp),
                        "--setenv".into(),
                        "XDG_RUNTIME_DIR".into(),
                        "/run/sandbox-xdg".into(),
                        "--setenv".into(),
                        "WAYLAND_DISPLAY".into(),
                        wayland_disp,
                    ]);
                }
            }
        }
        if let Ok(disp) = std::env::var("DISPLAY") {
            if !disp.is_empty() && Path::new("/tmp/.X11-unix").exists() {
                cmd.extend([
                    "--ro-bind-try".into(),
                    "/tmp/.X11-unix".into(),
                    "/tmp/.X11-unix".into(),
                    "--setenv".into(),
                    "DISPLAY".into(),
                    disp,
                ]);
            }
        }
    }

    if overlay_ok {
        cmd.extend([
            "--overlay-src".into(),
            parent.display().to_string(),
            "--tmp-overlay".into(),
            "/sandbox".into(),
        ]);
    } else {
        let copied = ephemeral_dir.join(&name);
        fs::copy(&abs_target, &copied).map_err(|e| SandboxError(e.to_string()))?;
        if let Ok(meta) = fs::metadata(&abs_target) {
            let mode = meta.permissions().mode() | 0o100;
            let _ = fs::set_permissions(&copied, fs::Permissions::from_mode(mode));
        }
        cmd.extend([
            "--bind".into(),
            ephemeral_dir.display().to_string(),
            "/sandbox".into(),
        ]);
    }

    cmd.extend(["--chdir".into(), "/sandbox".into(), "--".into()]);
    let mut inner_cmd = interpreter_for(&sandbox_target);
    let is_exec = fs::metadata(&abs_target)
        .map(|m| (m.permissions().mode() & 0o111) != 0)
        .unwrap_or(false);
    if inner_cmd[0] == sandbox_target && !is_exec {
        inner_cmd = vec!["/bin/sh".to_string(), sandbox_target];
    }
    cmd.extend(inner_cmd);

    Ok(SandboxRun {
        argv: cmd,
        workdir: ephemeral_dir,
        _tempdir: Some(tempdir),
    })
}

/// Launch `target_path` in an ephemeral sandbox. Caller should reap & call `run.cleanup()`.
pub fn spawn_detonate(
    target_path: &Path,
    allow_network: bool,
    allow_gui: bool,
) -> Result<(Child, SandboxRun), SandboxError> {
    let mut run = build_bwrap_command(target_path, allow_network, allow_gui, None)?;
    let mut cmd = Command::new(&run.argv[0]);
    cmd.args(&run.argv[1..])
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    unsafe {
        use std::os::unix::process::CommandExt;
        cmd.pre_exec(|| {
            libc::setsid();
            Ok(())
        });
    }
    match cmd.spawn() {
        Ok(child) => Ok((child, run)),
        Err(e) => {
            run.cleanup();
            Err(SandboxError(format!("Failed to launch sandbox: {}", e)))
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_is_detonatable_and_interpreter() {
        let tmp = tempfile::tempdir().unwrap();
        let py = tmp.path().join("script.py");
        fs::write(&py, "print(1)").unwrap();
        assert!(is_detonatable(&py));
        assert!(!is_detonatable(tmp.path()));
        assert_eq!(interpreter_for("/sandbox/script.py"), vec!["python3", "/sandbox/script.py"]);
    }
}
