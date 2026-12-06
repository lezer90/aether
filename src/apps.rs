//! Installed applications (freedesktop `.desktop` files) and MIME associations.
//!
//! Implements the parts of the Desktop Entry and MIME Applications Associations specs a
//! file manager needs: listing apps for a MIME type, the default app, launching with
//! field codes (`%f %F %u %U`), and setting a new default in `~/.config/mimeapps.list`.

use std::collections::{HashMap, HashSet};
use std::fs;
use std::os::unix::ffi::OsStrExt;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

fn home_dir() -> String {
    std::env::var("HOME")
        .ok()
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| "/".to_string())
}

fn expand_tilde(p: &str) -> String {
    if let Some(rest) = p.strip_prefix("~/") {
        format!("{}/{}", home_dir().trim_end_matches('/'), rest)
    } else if p == "~" {
        home_dir()
    } else {
        p.to_string()
    }
}

fn data_dirs() -> Vec<PathBuf> {
    let home = std::env::var("XDG_DATA_HOME")
        .ok()
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| expand_tilde("~/.local/share"));
    let dirs = std::env::var("XDG_DATA_DIRS")
        .ok()
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| "/usr/local/share:/usr/share".to_string());

    let mut out = Vec::new();
    let mut seen = HashSet::new();
    for d in std::iter::once(home)
        .chain(dirs.split(':').filter(|s| !s.is_empty()).map(String::from))
        .chain([
            expand_tilde("~/.local/share/flatpak/exports/share"),
            "/var/lib/flatpak/exports/share".to_string(),
        ])
    {
        if seen.insert(d.clone()) {
            out.push(PathBuf::from(d));
        }
    }
    out
}

fn config_dirs() -> Vec<PathBuf> {
    let home = std::env::var("XDG_CONFIG_HOME")
        .ok()
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| expand_tilde("~/.config"));
    let dirs = std::env::var("XDG_CONFIG_DIRS")
        .ok()
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| "/etc/xdg".to_string());

    let mut out = vec![PathBuf::from(home)];
    for d in dirs.split(':').filter(|s| !s.is_empty()) {
        out.push(PathBuf::from(d));
    }
    out
}

fn desktops() -> Vec<String> {
    std::env::var("XDG_CURRENT_DESKTOP")
        .unwrap_or_default()
        .split(':')
        .filter(|s| !s.is_empty())
        .map(|s| s.to_lowercase())
        .collect()
}

fn which(bin: &str) -> Option<PathBuf> {
    let p = Path::new(bin);
    if p.is_absolute() || bin.contains('/') {
        return p.is_file().then(|| p.to_path_buf());
    }
    let path_var = std::env::var_os("PATH")?;
    for dir in std::env::split_paths(&path_var) {
        let cand = dir.join(bin);
        if cand.is_file() {
            return Some(cand);
        }
    }
    None
}

fn shlex_split(input: &str) -> Result<Vec<String>, ()> {
    let mut args = Vec::new();
    let mut cur = String::new();
    let mut in_token = false;
    let mut in_single = false;
    let mut in_double = false;
    let mut chars = input.chars().peekable();

    while let Some(c) = chars.next() {
        if in_single {
            if c == '\'' {
                in_single = false;
            } else {
                cur.push(c);
            }
        } else if in_double {
            if c == '"' {
                in_double = false;
            } else if c == '\\' {
                if let Some(&next) = chars.peek() {
                    if matches!(next, '"' | '\\' | '$' | '`') {
                        cur.push(chars.next().unwrap());
                    } else {
                        cur.push('\\');
                    }
                } else {
                    return Err(());
                }
            } else {
                cur.push(c);
            }
        } else {
            match c {
                ' ' | '\t' | '\n' | '\r' => {
                    if in_token {
                        args.push(std::mem::take(&mut cur));
                        in_token = false;
                    }
                }
                '\'' => {
                    in_single = true;
                    in_token = true;
                }
                '"' => {
                    in_double = true;
                    in_token = true;
                }
                '\\' => {
                    in_token = true;
                    if let Some(next) = chars.next() {
                        cur.push(next);
                    } else {
                        return Err(());
                    }
                }
                _ => {
                    in_token = true;
                    cur.push(c);
                }
            }
        }
    }
    if in_single || in_double {
        return Err(());
    }
    if in_token {
        args.push(cur);
    }
    Ok(args)
}

fn file_uri(path: &str) -> String {
    let abs = if Path::new(path).is_absolute() {
        PathBuf::from(path)
    } else {
        std::env::current_dir().unwrap_or_default().join(path)
    };
    let mut out = String::from("file://");
    for &b in abs.as_os_str().as_bytes() {
        let unreserved =
            b.is_ascii_alphanumeric() || matches!(b, b'/' | b'-' | b'_' | b'.' | b'~');
        if unreserved {
            out.push(b as char);
        } else {
            out.push_str(&format!("%{:02X}", b));
        }
    }
    out
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DesktopApp {
    pub id: String,
    pub name: String,
    pub exec: String,
    pub icon: String,
    pub terminal: bool,
    pub mime_types: Vec<String>,
    pub no_display: bool,
    pub path: String,
    pub generic_name: String,
}

impl DesktopApp {
    /// Expand the `Exec` line for `files`.
    pub fn argv(&self, files: &[String]) -> Vec<String> {
        let parts = shlex_split(&self.exec)
            .unwrap_or_else(|()| self.exec.split_whitespace().map(String::from).collect());
        let mut out = Vec::new();
        let mut used = false;
        for p in parts {
            match p.as_str() {
                "%f" | "%u" => {
                    if let Some(first) = files.first() {
                        out.push(if p == "%f" {
                            first.clone()
                        } else {
                            file_uri(first)
                        });
                    }
                    used = true;
                }
                "%F" | "%U" => {
                    if p == "%F" {
                        out.extend(files.iter().cloned());
                    } else {
                        out.extend(files.iter().map(|f| file_uri(f)));
                    }
                    used = true;
                }
                "%i" => {
                    if !self.icon.is_empty() {
                        out.push("--icon".to_string());
                        out.push(self.icon.clone());
                    }
                }
                "%c" => out.push(self.name.clone()),
                "%k" => out.push(self.path.clone()),
                "%d" | "%D" | "%n" | "%N" | "%v" | "%m" => {}
                _ => out.push(p.replace("%%", "%")),
            }
        }
        if !used && !files.is_empty() {
            out.extend(files.iter().cloned());
        }
        out
    }

    pub fn accepts_multiple(&self) -> bool {
        self.exec.contains("%F") || self.exec.contains("%U")
    }
}

fn parse_ini_sections(content: &str) -> HashMap<String, Vec<(String, String)>> {
    let mut sections: HashMap<String, Vec<(String, String)>> = HashMap::new();
    let mut cur_sec: Option<String> = None;
    for raw in content.lines() {
        let line = raw.trim();
        if line.is_empty() || line.starts_with('#') || line.starts_with(';') {
            continue;
        }
        if line.starts_with('[') && line.ends_with(']') {
            cur_sec = Some(line[1..line.len() - 1].to_string());
            continue;
        }
        if let Some(ref sec) = cur_sec {
            if let Some((k, v)) = line.split_once('=') {
                sections
                    .entry(sec.clone())
                    .or_default()
                    .push((k.trim().to_string(), v.trim().to_string()));
            }
        }
    }
    sections
}

pub fn parse_desktop_file(path: &Path, app_id: &str) -> Option<DesktopApp> {
    let content = fs::read_to_string(path).ok()?;
    let sections = parse_ini_sections(&content);
    let entries = sections.get("Desktop Entry")?;
    let map: HashMap<&str, &str> = entries
        .iter()
        .map(|(k, v)| (k.as_str(), v.as_str()))
        .collect();

    if map.get("Type").copied().unwrap_or("Application") != "Application" {
        return None;
    }
    if map
        .get("Hidden")
        .is_some_and(|v| v.eq_ignore_ascii_case("true"))
    {
        return None;
    }
    let exec_line = map.get("Exec").copied().unwrap_or("").trim();
    if exec_line.is_empty() {
        return None;
    }
    let try_exec = map.get("TryExec").copied().unwrap_or("").trim();
    if !try_exec.is_empty() && which(try_exec).is_none() {
        return None;
    }

    let only: HashSet<String> = map
        .get("OnlyShowIn")
        .unwrap_or(&"")
        .split(';')
        .filter(|s| !s.is_empty())
        .map(|s| s.to_lowercase())
        .collect();
    let not_in: HashSet<String> = map
        .get("NotShowIn")
        .unwrap_or(&"")
        .split(';')
        .filter(|s| !s.is_empty())
        .map(|s| s.to_lowercase())
        .collect();
    let desk: HashSet<String> = desktops().into_iter().collect();
    let hidden =
        (!only.is_empty() && only.is_disjoint(&desk)) || !not_in.is_disjoint(&desk);

    let default_name = app_id.strip_suffix(".desktop").unwrap_or(app_id);
    Some(DesktopApp {
        id: app_id.to_string(),
        name: map.get("Name").copied().unwrap_or(default_name).to_string(),
        exec: exec_line.to_string(),
        icon: map.get("Icon").copied().unwrap_or("").to_string(),
        terminal: map
            .get("Terminal")
            .is_some_and(|v| v.eq_ignore_ascii_case("true")),
        mime_types: map
            .get("MimeType")
            .unwrap_or(&"")
            .split(';')
            .filter(|s| !s.is_empty())
            .map(String::from)
            .collect(),
        no_display: map
            .get("NoDisplay")
            .is_some_and(|v| v.eq_ignore_ascii_case("true"))
            || hidden,
        path: path.display().to_string(),
        generic_name: map.get("GenericName").copied().unwrap_or("").to_string(),
    })
}

#[derive(Debug, Default, Clone)]
struct MimeAssoc {
    default: HashMap<String, Vec<String>>,
    added: HashMap<String, Vec<String>>,
    removed: HashMap<String, Vec<String>>,
}

pub struct AppRegistry {
    pub apps: HashMap<String, DesktopApp>,
    assoc: MimeAssoc,
}

impl Default for AppRegistry {
    fn default() -> Self {
        Self::new()
    }
}

impl AppRegistry {
    pub fn new() -> Self {
        let mut reg = Self {
            apps: HashMap::new(),
            assoc: MimeAssoc::default(),
        };
        reg.reload();
        reg
    }

    pub fn reload(&mut self) {
        let mut apps = HashMap::new();
        for base in data_dirs() {
            let root = base.join("applications");
            if !root.is_dir() {
                continue;
            }
            let mut stack = vec![root.clone()];
            while let Some(dir) = stack.pop() {
                let Ok(entries) = fs::read_dir(&dir) else {
                    continue;
                };
                for entry in entries.flatten() {
                    let p = entry.path();
                    if p.is_dir() {
                        stack.push(p);
                    } else if p.extension().is_some_and(|e| e == "desktop") {
                        if let Ok(rel) = p.strip_prefix(&root) {
                            let app_id = rel.to_string_lossy().replace('/', "-");
                            if apps.contains_key(&app_id) {
                                continue;
                            }
                            if let Some(app) = parse_desktop_file(&p, &app_id) {
                                apps.insert(app_id, app);
                            }
                        }
                    }
                }
            }
        }
        self.apps = apps;
        self.assoc = Self::read_mimeapps();
    }

    fn read_mimeapps() -> MimeAssoc {
        let mut result = MimeAssoc::default();
        let mut files = Vec::new();
        let desk = desktops();
        for d in config_dirs() {
            for x in &desk {
                files.push(d.join(format!("{}-mimeapps.list", x)));
            }
            files.push(d.join("mimeapps.list"));
        }
        for d in data_dirs() {
            for x in &desk {
                files.push(d.join("applications").join(format!("{}-mimeapps.list", x)));
            }
            files.push(d.join("applications").join("mimeapps.list"));
        }

        for path in files {
            let Ok(content) = fs::read_to_string(&path) else {
                continue;
            };
            let sections = parse_ini_sections(&content);
            for (sec, target) in [
                ("Default Applications", &mut result.default),
                ("Added Associations", &mut result.added),
                ("Removed Associations", &mut result.removed),
            ] {
                if let Some(pairs) = sections.get(sec) {
                    for (mime, value) in pairs {
                        let bucket = target.entry(mime.clone()).or_default();
                        for id in value.split(';').filter(|s| !s.is_empty()) {
                            if !bucket.iter().any(|x| x == id) {
                                bucket.push(id.to_string());
                            }
                        }
                    }
                }
            }
        }
        result
    }

    pub fn for_mime(&self, mimes: &[String]) -> Vec<DesktopApp> {
        let mut seen = HashSet::new();
        let mut out = Vec::new();
        if let Some(default) = self.default_for(mimes) {
            seen.insert(default.id.clone());
            out.push(default);
        }

        let mut sorted_apps: Vec<&DesktopApp> = self.apps.values().collect();
        sorted_apps.sort_by(|a, b| a.name.to_lowercase().cmp(&b.name.to_lowercase()));

        for mime in mimes {
            let removed: HashSet<&str> = self
                .assoc
                .removed
                .get(mime)
                .map(|v| v.iter().map(String::as_str).collect())
                .unwrap_or_default();
            if let Some(added) = self.assoc.added.get(mime) {
                for app_id in added {
                    if let Some(app) = self.apps.get(app_id) {
                        if !seen.contains(app_id) && !removed.contains(app_id.as_str()) {
                            seen.insert(app_id.clone());
                            out.push(app.clone());
                        }
                    }
                }
            }
            for &app in &sorted_apps {
                if seen.contains(&app.id)
                    || removed.contains(app.id.as_str())
                    || !app.mime_types.contains(mime)
                {
                    continue;
                }
                seen.insert(app.id.clone());
                out.push(app.clone());
            }
        }
        out
    }

    pub fn default_for(&self, mimes: &[String]) -> Option<DesktopApp> {
        for mime in mimes {
            if let Some(ids) = self.assoc.default.get(mime) {
                for app_id in ids {
                    if let Some(app) = self.apps.get(app_id) {
                        return Some(app.clone());
                    }
                }
            }
        }
        for mime in mimes {
            if let Some(ids) = self.assoc.added.get(mime) {
                for app_id in ids {
                    if let Some(app) = self.apps.get(app_id) {
                        return Some(app.clone());
                    }
                }
            }
        }
        None
    }

    pub fn visible(&self) -> Vec<DesktopApp> {
        let mut out: Vec<DesktopApp> = self
            .apps
            .values()
            .filter(|a| !a.no_display)
            .cloned()
            .collect();
        out.sort_by(|a, b| a.name.to_lowercase().cmp(&b.name.to_lowercase()));
        out
    }

    pub fn set_default(&mut self, app: &DesktopApp, mime: &str) -> std::io::Result<()> {
        if which("xdg-mime").is_some() {
            if let Ok(out) = Command::new("xdg-mime")
                .args(["default", &app.id, mime])
                .output()
            {
                if out.status.success() {
                    self.assoc = Self::read_mimeapps();
                    return Ok(());
                }
            }
        }
        let path = config_dirs()[0].join("mimeapps.list");
        let content = fs::read_to_string(&path).unwrap_or_default();
        let mut lines: Vec<String> = content.lines().map(String::from).collect();
        let mut in_default = false;
        let mut found_sec = false;
        let mut updated = false;
        let new_line = format!("{}={};", mime, app.id);

        for line in &mut lines {
            let trimmed = line.trim();
            if trimmed.starts_with('[') && trimmed.ends_with(']') {
                if in_default && !updated {
                    // handled below
                }
                in_default = trimmed == "[Default Applications]";
                if in_default {
                    found_sec = true;
                }
            } else if in_default {
                if let Some((k, _)) = trimmed.split_once('=') {
                    if k.trim() == mime {
                        *line = new_line.clone();
                        updated = true;
                    }
                }
            }
        }
        if !found_sec {
            if !lines.is_empty() && !lines.last().unwrap().is_empty() {
                lines.push(String::new());
            }
            lines.push("[Default Applications]".to_string());
            lines.push(new_line);
        } else if !updated {
            if let Some(pos) = lines.iter().position(|l| l.trim() == "[Default Applications]") {
                lines.insert(pos + 1, new_line);
            }
        }

        if let Some(parent) = path.parent() {
            fs::create_dir_all(parent)?;
        }
        let tmp = PathBuf::from(format!("{}.tmp", path.display()));
        fs::write(&tmp, format!("{}\n", lines.join("\n")))?;
        fs::rename(&tmp, &path)?;
        self.assoc = Self::read_mimeapps();
        Ok(())
    }
}

pub fn launch(
    app: &DesktopApp,
    files: &[String],
    terminal_argv: Option<&[String]>,
    cwd: Option<&Path>,
) -> Result<(), String> {
    let batches: Vec<Vec<String>> = if app.accepts_multiple() || files.len() <= 1 {
        vec![files.to_vec()]
    } else {
        files.iter().map(|f| vec![f.clone()]).collect()
    };

    for batch in batches {
        let mut argv = app.argv(&batch);
        if app.terminal {
            if let Some(term) = terminal_argv {
                let mut combined = term.to_vec();
                combined.extend(argv);
                argv = combined;
            }
        }
        let prog = argv
            .first()
            .cloned()
            .unwrap_or_else(|| app.exec.clone());
        if argv.is_empty() || which(&prog).is_none() {
            return Err(format!("{} is not installed", prog));
        }
        let mut cmd = Command::new(&argv[0]);
        cmd.args(&argv[1..])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null());
        if let Some(dir) = cwd {
            if dir.is_dir() {
                cmd.current_dir(dir);
            }
        }
        unsafe {
            use std::os::unix::process::CommandExt;
            cmd.pre_exec(|| {
                libc::setsid();
                Ok(())
            });
        }
        cmd.spawn().map_err(|e| e.to_string())?;
    }
    Ok(())
}

pub fn launch_command(
    command: &str,
    files: &[String],
    cwd: Option<&Path>,
) -> Result<(), String> {
    let parts = shlex_split(command).map_err(|()| "Invalid command syntax".to_string())?;
    if parts.is_empty() {
        return Err("Empty command".to_string());
    }
    let app = DesktopApp {
        id: "custom".to_string(),
        name: parts[0].clone(),
        exec: command.to_string(),
        icon: String::new(),
        terminal: false,
        mime_types: Vec::new(),
        no_display: false,
        path: String::new(),
        generic_name: String::new(),
    };
    launch(&app, files, None, cwd)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_desktop_app_argv_expansion() {
        let app = DesktopApp {
            id: "test.desktop".into(),
            name: "TestApp".into(),
            exec: "myapp %c %U".into(),
            icon: "test-icon".into(),
            terminal: false,
            mime_types: vec!["text/plain".into()],
            no_display: false,
            path: "/usr/share/applications/test.desktop".into(),
            generic_name: String::new(),
        };
        let argv = app.argv(&["/tmp/hello world.txt".into()]);
        assert_eq!(
            argv,
            vec!["myapp", "TestApp", "file:///tmp/hello%20world.txt"]
        );
        assert!(app.accepts_multiple());
    }
}
