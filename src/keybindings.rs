//! Keyboard shortcut registry.
//!
//! Every command in Aether has a stable id (e.g. `edit.copy`). Users override shortcuts
//! in `config.json` under `"keybindings"`:
//!
//! ```json
//! "keybindings": {
//!     "view.toggle_hidden": ["Ctrl+H", "Alt+."],
//!     "go.home": "Alt+Home",
//!     "pane.split": []
//! }
//! ```
//!
//! Shortcut strings use portable text format ("Ctrl+Shift+N", "F2", "Alt+Left").

use serde_json::{Map, Value};
use std::collections::{BTreeMap, HashMap};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ActionDef {
    pub id: &'static str,
    pub label: &'static str,
    pub category: &'static str,
    pub defaults: &'static [&'static str],
    pub icon: &'static str,
}

const fn act(
    id: &'static str,
    label: &'static str,
    category: &'static str,
    defaults: &'static [&'static str],
    icon: &'static str,
) -> ActionDef {
    ActionDef {
        id,
        label,
        category,
        defaults,
        icon,
    }
}

pub const ACTIONS: &[ActionDef] = &[
    // File
    act("file.new_window", "New Window", "File", &["Ctrl+N"], "window-new"),
    act("file.new_tab", "New Tab", "File", &["Ctrl+T"], "tab-new"),
    act("file.close_tab", "Close Tab", "File", &["Ctrl+W"], "tab-close"),
    act("file.new_folder", "New Folder…", "File", &["Ctrl+Shift+N", "F10"], "folder-new"),
    act("file.new_file", "New File…", "File", &["Ctrl+Alt+N"], "document-new"),
    act("file.open", "Open", "File", &[], "document-open"),
    act("file.open_with", "Open With…", "File", &[], "system-run"),
    act("file.open_new_tab", "Open in New Tab", "File", &["Ctrl+Return"], "tab-new"),
    act("file.terminal", "Open Terminal Here", "File", &["F4", "Ctrl+Alt+T"], "utilities-terminal"),
    act("file.rename", "Rename…", "File", &["F2"], "edit-rename"),
    act("file.trash", "Move to Trash", "File", &["Del"], "user-trash"),
    act("file.delete", "Delete Permanently", "File", &["Shift+Del"], "edit-delete"),
    act("file.duplicate", "Duplicate", "File", &["Ctrl+D"], "edit-copy"),
    act("file.symlink", "Create Link", "File", &[], "insert-link"),
    act("file.compress", "Compress…", "File", &[], "archive-insert"),
    act("file.extract_here", "Extract Here", "File", &[], "archive-extract"),
    act("file.extract_to", "Extract To…", "File", &[], "archive-extract"),
    act("file.detonate", "Open in Isolated Sandbox", "File", &[], "security-high"),
    act("file.properties", "Properties", "File", &["Alt+Return"], "document-properties"),
    act("file.quit", "Quit", "File", &["Ctrl+Q"], "application-exit"),
    // Edit
    act("edit.undo", "Undo", "Edit", &["Ctrl+Z"], "edit-undo"),
    act("edit.cut", "Cut", "Edit", &["Ctrl+X"], "edit-cut"),
    act("edit.copy", "Copy", "Edit", &["Ctrl+C"], "edit-copy"),
    act("edit.paste", "Paste", "Edit", &["Ctrl+V"], "edit-paste"),
    act("edit.copy_path", "Copy Location", "Edit", &["Ctrl+Alt+C"], "edit-copy-path"),
    act("edit.select_all", "Select All", "Edit", &["Ctrl+A"], "edit-select-all"),
    act("edit.invert_selection", "Invert Selection", "Edit", &["Ctrl+Shift+A"], "edit-select-invert"),
    act("edit.filter", "Filter…", "Edit", &["Ctrl+I"], "view-filter"),
    act("edit.find", "Find Files…", "Edit", &["Ctrl+F"], "edit-find"),
    act("edit.content_search", "Search File Contents…", "Edit", &["Ctrl+Shift+F"], "edit-find-replace"),
    act("edit.copy_to_other", "Copy to Other Pane", "Edit", &["Shift+F5"], "edit-copy"),
    act("edit.move_to_other", "Move to Other Pane", "Edit", &["Shift+F6"], "go-next"),
    // View
    act("view.icons", "Icons", "View", &["Ctrl+1"], "view-list-icons"),
    act("view.compact", "Compact", "View", &["Ctrl+2"], "view-list-text"),
    act("view.details", "Details", "View", &["Ctrl+3"], "view-list-details"),
    act("view.canvas", "Spatial Canvas", "View", &["Ctrl+M"], "draw-freehand"),
    act("view.zoom_in", "Zoom In", "View", &["Ctrl++", "Ctrl+="], "zoom-in"),
    act("view.zoom_out", "Zoom Out", "View", &["Ctrl+-"], "zoom-out"),
    act("view.zoom_reset", "Reset Zoom", "View", &["Ctrl+0"], "zoom-original"),
    act("view.toggle_hidden", "Show Hidden Files", "View", &["Ctrl+H", "Alt+."], "view-hidden"),
    act("view.split", "Split View", "View", &["F3"], "view-split-left-right"),
    act("view.sidebar", "Show Sidebar", "View", &["F9"], "view-left-panel"),
    act("view.info_panel", "Show Information Panel", "View", &["F11"], "view-right-panel"),
    act("view.terminal", "Slide-Up Terminal", "View", &["Ctrl+`"], "utilities-terminal"),
    act("view.timeline", "Time-Travel Timeline", "View", &["Alt+T"], "document-open-recent"),
    act("view.menubar", "Show Menubar", "View", &["Ctrl+Shift+M"], "show-menu"),
    act("view.refresh", "Reload", "View", &["F5", "Ctrl+R"], "view-refresh"),
    act("view.location", "Edit Location", "View", &["Ctrl+L", "F6"], "edit-entry"),
    // Go
    act("go.back", "Back", "Go", &["Alt+Left", "Back"], "go-previous"),
    act("go.forward", "Forward", "Go", &["Alt+Right", "Forward"], "go-next"),
    act("go.up", "Up", "Go", &["Alt+Up", "Backspace"], "go-up"),
    act("go.home", "Home", "Go", &["Alt+Home"], "go-home"),
    act("go.trash", "Trash", "Go", &[], "user-trash"),
    act("go.root", "Root Folder", "Go", &[], "folder-root"),
    act("go.next_tab", "Next Tab", "Go", &["Ctrl+Tab", "Ctrl+PgDown"], "go-next"),
    act("go.prev_tab", "Previous Tab", "Go", &["Ctrl+Shift+Tab", "Ctrl+PgUp"], "go-previous"),
    act("go.other_pane", "Switch Pane", "Go", &["Tab"], "view-split-left-right"),
    act("go.bookmark_add", "Add to Places", "Go", &["Ctrl+B"], "bookmark-new"),
    // Tools
    act("tools.palette", "Command Palette…", "Tools", &["Ctrl+P", "Ctrl+Shift+P"], "system-search"),
    act("tools.clipboard", "Clipboard History", "Tools", &["Ctrl+Shift+V"], "edit-paste"),
    act("tools.reindex", "Re-index Content Search", "Tools", &[], "view-refresh"),
    act("tools.rice", "Rice Studio…", "Tools", &["Ctrl+Shift+R"], "preferences-desktop-theme"),
    act("tools.settings", "Settings…", "Tools", &["Ctrl+,"], "configure"),
    act("tools.keybindings", "Keyboard Shortcuts…", "Tools", &["Ctrl+Alt+,"], "configure-shortcuts"),
    act("help.updates", "Check for Updates…", "Help", &[], "system-software-update"),
    act("help.about", "About Aether", "Help", &[], "help-about"),
];

pub fn by_id(action_id: &str) -> Option<&'static ActionDef> {
    ACTIONS.iter().find(|a| a.id == action_id)
}

/// Keys that only make sense while a file view has focus (so text fields keep them).
pub const VIEW_SCOPED: &[&str] = &[
    "go.up",
    "file.trash",
    "file.delete",
    "go.other_pane",
    "edit.select_all",
    "edit.cut",
    "edit.copy",
    "edit.paste",
    "file.rename",
    "file.open_new_tab",
];

/// Canonical spelling so `'ctrl+shift+n'` and `'Shift+Ctrl+N'` compare equal.
pub fn normalize(seq: &str) -> String {
    let seq = seq.trim();
    if seq.is_empty() {
        return String::new();
    }
    let parts: Vec<&str> = if let Some(prefix) = seq.strip_suffix("++") {
        let mut v: Vec<&str> = prefix.split('+').collect();
        v.push("+");
        v
    } else {
        seq.split('+').collect()
    };

    const MODS_ORDER: &[&str] = &["Ctrl", "Alt", "Shift", "Meta"];
    let mut mods: Vec<&'static str> = Vec::new();
    let mut key = String::new();

    for p in parts {
        let trimmed = p.trim();
        let lp = trimmed.to_lowercase();
        let mapped_mod = match lp.as_str() {
            "control" | "ctrl" => Some("Ctrl"),
            "alt" => Some("Alt"),
            "shift" => Some("Shift"),
            "meta" | "super" | "win" => Some("Meta"),
            _ => None,
        };
        if let Some(m) = mapped_mod {
            mods.push(m);
        } else if !trimmed.is_empty() {
            key = trimmed.to_string();
        }
    }

    let key_lower = key.to_lowercase();
    let k = match key_lower.as_str() {
        "del" | "delete" => "Del".to_string(),
        "esc" | "escape" => "Esc".to_string(),
        "enter" | "return" => "Return".to_string(),
        "pgup" | "pageup" => "PgUp".to_string(),
        "pgdown" | "pagedown" => "PgDown".to_string(),
        "backspace" => "Backspace".to_string(),
        "space" => "Space".to_string(),
        "tab" => "Tab".to_string(),
        "home" => "Home".to_string(),
        "end" => "End".to_string(),
        "left" => "Left".to_string(),
        "right" => "Right".to_string(),
        "up" => "Up".to_string(),
        "down" => "Down".to_string(),
        "ins" | "insert" => "Ins".to_string(),
        _ => {
            let mut chars = key.chars();
            match chars.next() {
                None => String::new(),
                Some(first) => {
                    if chars.as_str().is_empty() {
                        first.to_uppercase().collect()
                    } else {
                        let first_up: String = first.to_uppercase().collect();
                        format!("{}{}", first_up, chars.as_str())
                    }
                }
            }
        }
    };

    let mut out_parts: Vec<String> = MODS_ORDER
        .iter()
        .filter(|m| mods.contains(m))
        .map(|m| (*m).to_string())
        .collect();
    out_parts.push(k);
    out_parts.join("+")
}

#[derive(Debug, Clone)]
pub struct Keymap {
    pub warnings: Vec<String>,
    pub bindings: HashMap<String, Vec<String>>,
}

impl Keymap {
    pub fn new(overrides: Option<&Map<String, Value>>) -> Self {
        let mut warnings = Vec::new();
        let mut bindings: HashMap<String, Vec<String>> = ACTIONS
            .iter()
            .map(|a| {
                (
                    a.id.to_string(),
                    a.defaults.iter().map(|s| normalize(s)).collect(),
                )
            })
            .collect();

        if let Some(ov) = overrides {
            for (action_id, value) in ov {
                if by_id(action_id).is_none() {
                    warnings.push(format!("keybindings: unknown action '{}'", action_id));
                    continue;
                }
                let seqs: Option<Vec<&str>> = match value {
                    Value::String(s) => Some(vec![s.as_str()]),
                    Value::Array(arr) => arr.iter().map(|v| v.as_str()).collect(),
                    _ => None,
                };
                let Some(seqs) = seqs else {
                    warnings.push(format!(
                        "keybindings: '{}' must be a string or a list of strings",
                        action_id
                    ));
                    continue;
                };
                bindings.insert(
                    action_id.clone(),
                    seqs.into_iter()
                        .map(normalize)
                        .filter(|n| !n.is_empty())
                        .collect(),
                );
            }
        }

        let mut km = Self { warnings, bindings };
        for (seq, ids) in km.conflicts() {
            km.warnings
                .push(format!("keybindings: {} is used by {}", seq, ids.join(", ")));
        }
        km
    }

    pub fn get(&self, action_id: &str) -> &[String] {
        self.bindings
            .get(action_id)
            .map(Vec::as_slice)
            .unwrap_or(&[])
    }

    pub fn set(&mut self, action_id: &str, seqs: &[String]) {
        self.bindings.insert(
            action_id.to_string(),
            seqs.iter()
                .map(|s| normalize(s))
                .filter(|n| !n.is_empty())
                .collect(),
        );
    }

    pub fn conflicts(&self) -> BTreeMap<String, Vec<String>> {
        let mut seen: BTreeMap<String, Vec<String>> = BTreeMap::new();
        for a in ACTIONS {
            if let Some(seqs) = self.bindings.get(a.id) {
                for s in seqs {
                    seen.entry(s.clone()).or_default().push(a.id.to_string());
                }
            }
        }
        seen.into_iter()
            .filter(|(_, ids)| ids.len() > 1)
            .collect()
    }

    pub fn who_uses(&self, seq: &str, exclude: &str) -> Vec<String> {
        let n = normalize(seq);
        ACTIONS
            .iter()
            .filter(|a| a.id != exclude)
            .filter(|a| self.bindings.get(a.id).is_some_and(|seqs| seqs.contains(&n)))
            .map(|a| a.id.to_string())
            .collect()
    }

    /// Only what differs from the defaults (what gets written to `config.json`).
    pub fn overrides(&self) -> BTreeMap<String, Vec<String>> {
        let mut out = BTreeMap::new();
        for a in ACTIONS {
            let default: Vec<String> = a.defaults.iter().map(|s| normalize(s)).collect();
            let current = self.bindings.get(a.id).cloned().unwrap_or_default();
            if current != default {
                out.insert(a.id.to_string(), current);
            }
        }
        out
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_normalize() {
        assert_eq!(normalize("ctrl+shift+n"), "Ctrl+Shift+N");
        assert_eq!(normalize("Shift+Ctrl+n"), "Ctrl+Shift+N");
        assert_eq!(normalize("Ctrl++"), "Ctrl++");
        assert_eq!(normalize("delete"), "Del");
        assert_eq!(normalize("enter"), "Return");
        assert_eq!(normalize("  "), "");
    }

    #[test]
    fn test_keymap_overrides_and_conflicts() {
        let mut ov = Map::new();
        ov.insert("go.home".into(), Value::String("Alt+Home".into()));
        ov.insert("view.split".into(), Value::Array(vec![]));
        ov.insert("unknown.act".into(), Value::String("Ctrl+K".into()));

        let km = Keymap::new(Some(&ov));
        assert_eq!(km.get("go.home"), &["Alt+Home".to_string()]);
        assert!(km.get("view.split").is_empty());
        assert_eq!(km.warnings.len(), 1);
        assert!(km.overrides().contains_key("view.split"));
        assert!(!km.overrides().contains_key("go.home"));
    }
}
