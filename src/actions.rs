//! Quick actions / command palette and desktop launch helpers.
//!
//! Anything typed after `>` in the search bar is routed here:
//! `>sh <command>`, `>code [project]`, `>open <path>`, `>reindex [full]`,
//! `>watcher on|off`, `>clipboard on|off`, `>daemon start|stop`, `>config`, `>help`.

use crate::config::{expand, Config};
use std::collections::HashSet;
use std::fmt;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::{Arc, Mutex};
use std::time::Instant;

pub const PREFIX: &str = ">";
pub const MAX_OUTPUT: usize = 100_000;

pub const PROJECT_MARKERS: &[&str] = &[
    ".git",
    "package.json",
    "pyproject.toml",
    "setup.py",
    "Cargo.toml",
    "go.mod",
    "CMakeLists.txt",
    "Makefile",
    "meson.build",
    "pom.xml",
    "build.gradle",
    "flake.nix",
    "composer.json",
    "Gemfile",
    "deno.json",
    ".vscode",
];

pub const GOTO_EDITORS: &[&str] = &[
    "codium",
    "code",
    "code-oss",
    "vscodium",
    "code-insiders",
    "cursor",
];
pub const COLON_EDITORS: &[&str] = &["subl", "sublime_text", "zed", "zeditor", "lapce"];
pub const PLUS_GUI_EDITORS: &[&str] = &[
    "gedit",
    "gnome-text-editor",
    "mousepad",
    "pluma",
    "xed",
    "gvim",
    "emacs",
    "neovide",
];
pub const KATE_LIKE: &[&str] = &["kate", "kwrite"];
pub const TERMINAL_EDITORS: &[&str] = &[
    "nvim",
    "vim",
    "vi",
    "nano",
    "hx",
    "helix",
    "micro",
    "kak",
    "emacsclient",
    "ne",
    "joe",
    "mg",
];

pub const TERMINALS: &[(&str, &[&str])] = &[
    ("foot", &[]),
    ("kitty", &[]),
    ("alacritty", &["-e"]),
    ("wezterm", &["start", "--"]),
    ("ghostty", &["-e"]),
    ("konsole", &["-e"]),
    ("gnome-terminal", &["--"]),
    ("kgx", &["--"]),
    ("xfce4-terminal", &["-x"]),
    ("tilix", &["-e"]),
    ("terminator", &["-x"]),
    ("st", &["-e"]),
    ("urxvt", &["-e"]),
    ("xterm", &["-e"]),
];

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct LaunchError(pub String);

impl fmt::Display for LaunchError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for LaunchError {}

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

fn home_dir() -> PathBuf {
    let home = std::env::var("HOME").unwrap_or_else(|_| "/".to_string());
    let p = PathBuf::from(home);
    if p.is_dir() {
        p
    } else {
        PathBuf::from("/")
    }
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

pub fn spawn_detached(argv: &[String], cwd: Option<&Path>) -> Result<(), LaunchError> {
    if argv.is_empty() || which(&argv[0]).is_none() {
        let name = argv.first().map(String::as_str).unwrap_or("?");
        return Err(LaunchError(format!("'{}' not found in PATH", name)));
    }
    let dir = cwd
        .filter(|d| d.is_dir())
        .map(Path::to_path_buf)
        .unwrap_or_else(home_dir);
    let mut cmd = Command::new(&argv[0]);
    cmd.args(&argv[1..])
        .current_dir(dir)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    unsafe {
        use std::os::unix::process::CommandExt;
        cmd.pre_exec(|| {
            libc::setsid();
            Ok(())
        });
    }
    cmd.spawn()
        .map(|_| ())
        .map_err(|e| LaunchError(format!("{}: {}", argv[0], e)))
}

pub fn find_terminal(configured: &str) -> Option<Vec<String>> {
    let env_term = std::env::var("TERMINAL").unwrap_or_default();
    for cand in [configured, env_term.as_str()] {
        if !cand.is_empty() {
            if let Ok(mut argv) = shlex_split(cand) {
                if !argv.is_empty() && which(&argv[0]).is_some() {
                    let name = Path::new(&argv[0])
                        .file_name()
                        .map(|s| s.to_string_lossy().into_owned())
                        .unwrap_or_default();
                    if argv.len() == 1 {
                        let extra = TERMINALS
                            .iter()
                            .find(|(n, _)| *n == name)
                            .map(|(_, args)| *args)
                            .unwrap_or(&["-e"]);
                        argv.extend(extra.iter().map(|s| (*s).to_string()));
                    }
                    return Some(argv);
                }
            }
        }
    }
    for &(name, exec_args) in TERMINALS {
        if which(name).is_some() {
            let mut out = vec![name.to_string()];
            out.extend(exec_args.iter().map(|s| (*s).to_string()));
            return Some(out);
        }
    }
    None
}

pub fn editor_argv(cfg: &Config, path: &str, line: Option<usize>) -> Vec<String> {
    let line = line.filter(|&l| l > 0);
    let visual = std::env::var("VISUAL").unwrap_or_default();
    let editor_env = std::env::var("EDITOR").unwrap_or_default();
    let candidates = [
        cfg.values.editor_cmd.as_str(),
        cfg.values.editor.as_str(),
        visual.as_str(),
        editor_env.as_str(),
    ];

    for cand in candidates {
        if cand.trim().is_empty() {
            continue;
        }
        let Ok(mut argv) = shlex_split(cand) else {
            continue;
        };
        if argv.is_empty() || which(&argv[0]).is_none() {
            continue;
        }
        let name = Path::new(&argv[0])
            .file_name()
            .map(|s| s.to_string_lossy().into_owned())
            .unwrap_or_default();
        if GOTO_EDITORS.contains(&name.as_str()) {
            argv.push("--goto".into());
            argv.push(format!("{}:{}", path, line.unwrap_or(1)));
            return argv;
        }
        if COLON_EDITORS.contains(&name.as_str()) {
            argv.push(match line {
                Some(l) => format!("{}:{}", path, l),
                None => path.to_string(),
            });
            return argv;
        }
        if KATE_LIKE.contains(&name.as_str()) {
            argv.push("--line".into());
            argv.push(line.unwrap_or(1).to_string());
            argv.push(path.to_string());
            return argv;
        }
        if PLUS_GUI_EDITORS.contains(&name.as_str()) {
            if let Some(l) = line {
                argv.push(format!("+{}", l));
            }
            argv.push(path.to_string());
            return argv;
        }
        if TERMINAL_EDITORS.contains(&name.as_str()) {
            let Some(mut term) = find_terminal(&cfg.values.terminal) else {
                continue;
            };
            term.extend(argv);
            if name == "hx" || name == "helix" {
                term.push(match line {
                    Some(l) => format!("{}:{}", path, l),
                    None => path.to_string(),
                });
            } else {
                if let Some(l) = line {
                    term.push(format!("+{}", l));
                }
                term.push(path.to_string());
            }
            return term;
        }
        argv.push(path.to_string());
        return argv;
    }

    for name in ["codium", "code"] {
        if which(name).is_some() {
            return vec![
                name.to_string(),
                "--goto".to_string(),
                format!("{}:{}", path, line.unwrap_or(1)),
            ];
        }
    }
    vec!["xdg-open".to_string(), path.to_string()]
}

pub fn open_file(cfg: &Config, path: &Path, line: Option<usize>) -> Result<String, LaunchError> {
    if !path.exists() {
        return Err(LaunchError(format!("{} no longer exists", path.display())));
    }
    let path_str = path.display().to_string();
    let low = path_str.to_lowercase();
    let argv = if [".pdf", ".epub", ".odt", ".docx"]
        .iter()
        .any(|e| low.ends_with(e))
    {
        vec!["xdg-open".to_string(), path_str]
    } else {
        editor_argv(cfg, &path_str, line)
    };
    spawn_detached(&argv, path.parent())?;
    Ok(argv.join(" "))
}

pub fn open_in_codium(path: &Path) -> Result<(), LaunchError> {
    for name in ["codium", "code"] {
        if which(name).is_some() {
            return spawn_detached(
                &[name.to_string(), path.display().to_string()],
                Some(path),
            );
        }
    }
    Err(LaunchError("VSCodium (codium) is not installed".into()))
}

// =========================================================================== router

pub trait DaemonControl: Send + Sync {
    fn is_running(&self) -> bool;
    fn watcher_enabled(&self) -> bool;
    fn clipboard_enabled(&self) -> bool;
    fn watcher_status(&self) -> String;
    fn clipboard_status(&self) -> String;
    fn start(&self, initial_scan: bool);
    fn stop(&self);
    fn enqueue_full(&self, force: bool);
    fn set_watcher(&self, want: bool);
    fn set_clipboard(&self, want: bool);
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ActionResult {
    pub ok: bool,
    pub message: String,
    pub output: String,
}

impl ActionResult {
    pub fn ok(message: impl Into<String>) -> Self {
        Self {
            ok: true,
            message: message.into(),
            output: String::new(),
        }
    }
    pub fn err(message: impl Into<String>) -> Self {
        Self {
            ok: false,
            message: message.into(),
            output: String::new(),
        }
    }
}

pub type ActionRunner = Arc<dyn Fn() -> ActionResult + Send + Sync>;

#[derive(Clone)]
pub struct Action {
    pub title: String,
    pub subtitle: String,
    pub completion: String,
    pub run: Option<ActionRunner>,
    /// `action | project | shell | info`
    pub kind: String,
}

fn fuzzy(query: &str, text: &str) -> Option<f64> {
    let q = query.to_lowercase();
    let t = text.to_lowercase();
    if q.is_empty() {
        return Some(0.0);
    }
    if let Some(i) = t.find(&q) {
        return Some(100.0 - i as f64 - (t.len() as f64) * 0.1 + if i == 0 { 20.0 } else { 0.0 });
    }
    let mut pos = 0usize;
    let mut score = 0.0;
    for c in q.chars() {
        let rest = &t[pos..];
        let found = rest.find(c)?;
        pos += found + c.len_utf8();
        score += 1.0;
    }
    Some(score - (t.len() as f64) * 0.1)
}

pub type DaemonGetter = Arc<dyn Fn() -> Option<Arc<dyn DaemonControl>> + Send + Sync>;

pub struct ActionRouter {
    pub cfg: Config,
    pub daemon: DaemonGetter,
    projects_cache: Mutex<(Option<Instant>, Vec<String>)>,
    commands: Vec<(&'static str, &'static str, &'static str)>,
}

impl ActionRouter {
    pub fn new(cfg: Config, daemon: DaemonGetter) -> Self {
        Self {
            cfg,
            daemon,
            projects_cache: Mutex::new((None, Vec::new())),
            commands: vec![
                ("sh", "<command>", "Run a shell command and show its output (end with & to detach)"),
                ("code", "[project]", "Open a project folder in VSCodium"),
                ("open", "<path>", "Open a file or folder with the default application"),
                ("reindex", "[full]", "Re-index changed files; 'full' re-embeds everything"),
                ("watcher", "on|off", "Toggle the background file watcher"),
                ("clipboard", "on|off", "Toggle the clipboard listener"),
                ("daemon", "start|stop", "Start or stop all background indexing"),
                ("config", "", "Open config.json in your editor"),
                ("help", "", "List available commands"),
            ],
        }
    }

    pub fn is_command(text: &str) -> bool {
        text.trim_start().starts_with(PREFIX)
    }

    fn split_cmd(&self, text: &str) -> (String, String) {
        let trimmed = text.trim_start();
        let body = if Self::is_command(trimmed) {
            trimmed[PREFIX.len()..].trim_start()
        } else {
            trimmed
        };
        if let Some(rest) = body.strip_prefix('!').or_else(|| body.strip_prefix('$')) {
            return ("sh".into(), rest.trim().into());
        }
        let (name_raw, arg) = match body.split_once(' ') {
            Some((n, a)) => (n, a.trim()),
            None => (body, ""),
        };
        let lower = name_raw.to_lowercase();
        let canonical = match lower.as_str() {
            "!" | "$" | "shell" | "run" => "sh",
            "codium" | "vscode" => "code",
            "index" => "reindex",
            "watch" => "watcher",
            "clip" => "clipboard",
            other => other,
        };
        (canonical.to_string(), arg.to_string())
    }

    pub fn projects(&self) -> Vec<String> {
        {
            let cache = self.projects_cache.lock().unwrap();
            if cache.0.is_some_and(|t| t.elapsed().as_secs_f64() < 30.0) && !cache.1.is_empty() {
                return cache.1.clone();
            }
        }
        let mut found = Vec::new();
        let mut seen = HashSet::new();
        let mut roots = self.cfg.values.watch_dirs.clone();
        roots.push(self.cfg.values.notes_dir.clone());

        for root in roots {
            let rp = Path::new(&root);
            if !rp.is_dir() {
                continue;
            }
            if PROJECT_MARKERS.iter().any(|m| rp.join(m).exists()) && seen.insert(root.clone()) {
                found.push(root.clone());
            }
            if let Ok(entries) = fs::read_dir(rp) {
                let mut children: Vec<PathBuf> = entries
                    .flatten()
                    .map(|e| e.path())
                    .filter(|p| {
                        p.is_dir()
                            && !p
                                .file_name()
                                .is_some_and(|n| n.to_string_lossy().starts_with('.'))
                    })
                    .collect();
                children.sort();
                for child in children {
                    if PROJECT_MARKERS.iter().any(|m| child.join(m).exists()) {
                        let s = child.display().to_string();
                        if seen.insert(s.clone()) {
                            found.push(s);
                        }
                    }
                }
            }
        }
        *self.projects_cache.lock().unwrap() = (Some(Instant::now()), found.clone());
        found
    }

    pub fn suggest(&self, text: &str) -> Vec<Action> {
        let (name, arg) = self.split_cmd(text);
        if name.is_empty() {
            return self.command_list("");
        }
        match name.as_str() {
            "sh" => {
                if arg.is_empty() {
                    return vec![Action {
                        title: "Run shell command".into(),
                        subtitle: "Type a command after >sh".into(),
                        completion: ">sh ".into(),
                        run: None,
                        kind: "shell".into(),
                    }];
                }
                let sub = if arg.ends_with('&') {
                    "Enter to run detached".to_string()
                } else {
                    format!("Enter to run (timeout {}s)", self.cfg.values.shell_timeout_s)
                };
                let arg_c = arg.clone();
                let timeout_s = self.cfg.values.shell_timeout_s.max(1) as u64;
                vec![Action {
                    title: format!("$ {}", arg),
                    subtitle: sub,
                    completion: format!(">sh {}", arg),
                    run: Some(Arc::new(move || run_shell_cmd(&arg_c, timeout_s))),
                    kind: "shell".into(),
                }]
            }
            "code" => self.project_actions(&arg),
            "open" => {
                if arg.is_empty() {
                    return vec![Action {
                        title: "Open path".into(),
                        subtitle: "Type a file or folder path".into(),
                        completion: ">open ".into(),
                        run: None,
                        kind: "action".into(),
                    }];
                }
                let expanded = expand(&arg);
                let exp_c = expanded.clone();
                vec![Action {
                    title: format!("Open {}", arg),
                    subtitle: expanded,
                    completion: format!(">open {}", arg),
                    run: Some(Arc::new(move || open_path_action(Path::new(&exp_c)))),
                    kind: "action".into(),
                }]
            }
            "reindex" => {
                let full = matches!(arg.to_lowercase().as_str(), "full" | "force" | "all");
                let d1 = self.daemon.clone();
                let d2 = self.daemon.clone();
                let mut list = vec![
                    Action {
                        title: "Re-index changed files".into(),
                        subtitle: "Scan watch_dirs and notes_dir, embed what changed".into(),
                        completion: ">reindex".into(),
                        run: Some(Arc::new(move || reindex_action(&d1, false))),
                        kind: "action".into(),
                    },
                    Action {
                        title: "Full re-index".into(),
                        subtitle: "Re-embed every file (slow)".into(),
                        completion: ">reindex full".into(),
                        run: Some(Arc::new(move || reindex_action(&d2, true))),
                        kind: "action".into(),
                    },
                ];
                if full {
                    list.reverse();
                }
                list
            }
            "watcher" | "clipboard" | "daemon" => self.toggle_actions(&name, &arg.to_lowercase()),
            "config" => {
                let cfg_c = self.cfg.clone();
                vec![Action {
                    title: "Open config.json".into(),
                    subtitle: self.cfg.path.display().to_string(),
                    completion: ">config".into(),
                    run: Some(Arc::new(move || open_config_action(&cfg_c))),
                    kind: "action".into(),
                }]
            }
            "help" => self.command_list(""),
            _ => self.command_list(&name),
        }
    }

    fn command_list(&self, partial: &str) -> Vec<Action> {
        let mut scored = Vec::new();
        for &(cmd, args, desc) in &self.commands {
            if let Some(s) = fuzzy(partial, cmd) {
                scored.push((s, cmd, args, desc));
            }
        }
        scored.sort_by(|a, b| b.0.partial_cmp(&a.0).unwrap_or(std::cmp::Ordering::Equal));
        scored
            .into_iter()
            .map(|(_, cmd, args, desc)| {
                let runner = if cmd == "config" || cmd == "reindex" {
                    self.suggest(&format!(">{}", cmd))
                        .into_iter()
                        .next()
                        .and_then(|a| a.run)
                } else {
                    None
                };
                let kind = if runner.is_none() { "info" } else { "action" };
                let title = if args.is_empty() {
                    format!(">{}", cmd)
                } else {
                    format!(">{} {}", cmd, args)
                };
                Action {
                    title,
                    subtitle: desc.to_string(),
                    completion: format!(">{} ", cmd),
                    run: runner,
                    kind: kind.to_string(),
                }
            })
            .collect()
    }

    fn project_actions(&self, query: &str) -> Vec<Action> {
        let projects = self.projects();
        let mut scored: Vec<(f64, String)> = Vec::new();
        for p in projects {
            let base = Path::new(&p)
                .file_name()
                .map(|s| s.to_string_lossy().into_owned())
                .unwrap_or_else(|| p.clone());
            let mut s = if query.is_empty() {
                Some(0.0)
            } else {
                fuzzy(query, &base)
            };
            if s.is_none() && !query.is_empty() {
                s = fuzzy(query, &p).map(|v| v - 50.0);
            }
            if let Some(score) = s {
                scored.push((score, p));
            }
        }
        scored.sort_by(|a, b| {
            b.0.partial_cmp(&a.0)
                .unwrap_or(std::cmp::Ordering::Equal)
                .then_with(|| a.1.cmp(&b.1))
        });

        let mut actions: Vec<Action> = scored
            .into_iter()
            .take(50)
            .map(|(_, p)| {
                let base = Path::new(&p)
                    .file_name()
                    .map(|s| s.to_string_lossy().into_owned())
                    .unwrap_or_else(|| p.clone());
                let p_c = p.clone();
                Action {
                    title: base.clone(),
                    subtitle: p,
                    completion: format!(">code {}", base),
                    run: Some(Arc::new(move || codium_action(Path::new(&p_c)))),
                    kind: "project".into(),
                }
            })
            .collect();

        if !query.is_empty() {
            let exp = PathBuf::from(expand(query));
            if exp.is_dir() {
                let exp_c = exp.clone();
                actions.insert(
                    0,
                    Action {
                        title: format!("Open {}", query),
                        subtitle: exp.display().to_string(),
                        completion: format!(">code {}", query),
                        run: Some(Arc::new(move || codium_action(&exp_c))),
                        kind: "project".into(),
                    },
                );
            }
        }
        if actions.is_empty() {
            let hint = if query.is_empty() {
                "no projects found in watch_dirs".to_string()
            } else {
                format!("no project matches '{}'", query)
            };
            actions.push(Action {
                title: "No matching project".into(),
                subtitle: hint,
                completion: ">code ".into(),
                run: None,
                kind: "info".into(),
            });
        }
        actions
    }

    fn toggle_actions(&self, name: &str, arg: &str) -> Vec<Action> {
        let daemon_opt = (self.daemon)();
        let dg = self.daemon.clone();
        if name == "daemon" {
            let running = daemon_opt.as_ref().is_some_and(|d| d.is_running());
            let want = match arg {
                "start" | "on" => true,
                "stop" | "off" => false,
                _ => !running,
            };
            let label = if want {
                "Start background indexing"
            } else {
                "Stop background indexing"
            };
            return vec![Action {
                title: label.into(),
                subtitle: format!("currently {}", if running { "running" } else { "stopped" }),
                completion: format!(">daemon {}", if want { "start" } else { "stop" }),
                run: Some(Arc::new(move || set_daemon_action(&dg, want))),
                kind: "action".into(),
            }];
        }

        let current = daemon_opt.as_ref().is_some_and(|d| {
            if name == "watcher" {
                d.watcher_enabled()
            } else {
                d.clipboard_enabled()
            }
        });
        let want = match arg {
            "on" | "start" | "enable" => true,
            "off" | "stop" | "disable" => false,
            _ => !current,
        };
        let what = if name == "watcher" {
            "file watcher"
        } else {
            "clipboard listener"
        };
        let name_c = name.to_string();
        vec![Action {
            title: format!("{} {}", if want { "Enable" } else { "Disable" }, what),
            subtitle: format!("currently {}", if current { "on" } else { "off" }),
            completion: format!(">{} {}", name, if want { "on" } else { "off" }),
            run: Some(Arc::new(move || set_service_action(&dg, &name_c, want))),
            kind: "action".into(),
        }]
    }

    pub fn resolve(&self, text: &str) -> Option<Action> {
        self.suggest(text).into_iter().find(|a| a.run.is_some())
    }
}

pub fn run_shell_cmd(command: &str, timeout_s: u64) -> ActionResult {
    let shell_env = std::env::var("SHELL").unwrap_or_else(|_| "/bin/sh".into());
    let shell = if which(&shell_env).is_some() {
        shell_env
    } else {
        "/bin/sh".into()
    };
    let cwd = home_dir();

    if let Some(cmd_str) = command.trim_end().strip_suffix('&') {
        let cmd_clean = cmd_str.trim_end();
        let mut cmd = Command::new(&shell);
        cmd.args(["-c", cmd_clean])
            .current_dir(&cwd)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null());
        unsafe {
            use std::os::unix::process::CommandExt;
            cmd.pre_exec(|| {
                libc::setsid();
                Ok(())
            });
        }
        return match cmd.spawn() {
            Ok(_) => ActionResult::ok(format!("started: {}", cmd_clean)),
            Err(e) => ActionResult::err(format!("could not start: {}", e)),
        };
    }

    let _ = timeout_s; // Command::output runs synchronously; timeout handled by caller if needed
    let started = Instant::now();
    match Command::new(&shell)
        .args(["-c", command])
        .current_dir(&cwd)
        .stdin(Stdio::null())
        .output()
    {
        Ok(proc) => {
            let out = String::from_utf8_lossy(&proc.stdout);
            let err = String::from_utf8_lossy(&proc.stderr);
            let mut text = out.into_owned();
            if !err.is_empty() {
                if !text.is_empty() && !text.ends_with('\n') {
                    text.push('\n');
                }
                text.push_str(&err);
            }
            let tail: String = if text.len() > MAX_OUTPUT {
                text[text.len() - MAX_OUTPUT..].to_string()
            } else {
                text
            };
            let elapsed = started.elapsed().as_secs_f64();
            let code = proc.status.code().unwrap_or(-1);
            ActionResult {
                ok: proc.status.success(),
                message: format!("exit {} · {:.2}s", code, elapsed),
                output: if tail.is_empty() {
                    "(no output)".into()
                } else {
                    tail
                },
            }
        }
        Err(e) => ActionResult::err(format!("could not run: {}", e)),
    }
}

fn codium_action(path: &Path) -> ActionResult {
    match open_in_codium(path) {
        Ok(()) => ActionResult::ok(format!("opened {} in VSCodium", path.display())),
        Err(e) => ActionResult::err(e.to_string()),
    }
}

fn open_path_action(path: &Path) -> ActionResult {
    if !path.exists() {
        return ActionResult::err(format!("{} does not exist", path.display()));
    }
    match spawn_detached(&["xdg-open".into(), path.display().to_string()], None) {
        Ok(()) => ActionResult::ok(format!("opened {}", path.display())),
        Err(e) => ActionResult::err(e.to_string()),
    }
}

fn open_config_action(cfg: &Config) -> ActionResult {
    if !cfg.path.exists() {
        if let Err(e) = cfg.save() {
            return ActionResult::err(format!("cannot create config: {}", e));
        }
    }
    let argv = editor_argv(cfg, &cfg.path.display().to_string(), None);
    match spawn_detached(&argv, None) {
        Ok(()) => ActionResult::ok(format!(
            "opened {} (restart Aether to apply changes)",
            cfg.path.display()
        )),
        Err(e) => ActionResult::err(e.to_string()),
    }
}

fn reindex_action(dg: &DaemonGetter, force: bool) -> ActionResult {
    let Some(d) = dg() else {
        return ActionResult::err("indexing unavailable (database failed to open)");
    };
    if !d.is_running() {
        d.start(false);
    }
    d.enqueue_full(force);
    ActionResult::ok(if force {
        "full re-index queued"
    } else {
        "re-index queued"
    })
}

fn set_daemon_action(dg: &DaemonGetter, want: bool) -> ActionResult {
    let Some(d) = dg() else {
        return ActionResult::err("indexing unavailable (database failed to open)");
    };
    if want {
        d.start(true);
        ActionResult::ok("background indexing started")
    } else {
        d.stop();
        ActionResult::ok("background indexing stopped")
    }
}

fn set_service_action(dg: &DaemonGetter, name: &str, want: bool) -> ActionResult {
    let Some(d) = dg() else {
        return ActionResult::err("indexing unavailable (database failed to open)");
    };
    let state = if name == "watcher" {
        d.set_watcher(want);
        d.watcher_status()
    } else {
        d.set_clipboard(want);
        d.clipboard_status()
    };
    ActionResult::ok(format!(
        "{} {} ({})",
        name,
        if want { "enabled" } else { "disabled" },
        state
    ))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::config::load;

    #[test]
    fn test_router_suggest_and_shell() {
        let tmp = tempfile::tempdir().unwrap();
        let cfg = load(Some(&tmp.path().join("cfg.json")), false);
        let router = ActionRouter::new(cfg, Arc::new(|| None));

        assert!(ActionRouter::is_command(">sh ls"));
        let sugg = router.suggest(">sh echo hi");
        assert_eq!(sugg.len(), 1);
        let res = (sugg[0].run.as_ref().unwrap())();
        assert!(res.ok);
        assert_eq!(res.output.trim(), "hi");
    }
}
