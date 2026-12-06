//! Ricing model: palettes, full presets, and how a rice becomes theme tokens.
//!
//! Everything the Rice Studio edits lives in one dict, `config["rice"]`. From it we derive
//! `config["theme"]` (colour/radius/font tokens the stylesheet understands) and the motion
//! settings read by `ui::motion`.

use serde_json::{Map, Value};
use std::collections::HashMap;
use std::sync::LazyLock;

pub const MOTION_LEVELS: &[&str] = &["off", "subtle", "lively", "unhinged"];
pub const BACKGROUNDS: &[&str] = &["none", "aurora", "particles", "aurora+particles", "starfield"];
pub const DENSITIES: &[&str] = &["compact", "cozy", "comfy"];

#[derive(Debug, Clone, Copy)]
pub struct PaletteDef {
    pub mode: &'static str,
    pub window: &'static str,
    pub surface: &'static str,
    pub text: &'static str,
    pub accent: &'static str,
    pub glow: &'static str,
    pub gold: &'static str,
}

pub const PALETTES: &[(&str, PaletteDef)] = &[
    (
        "Sculk",
        PaletteDef {
            mode: "sculk",
            window: "#0a0e14",
            surface: "#121820",
            text: "#e6edf3",
            accent: "#00bcd4",
            glow: "#80d8ff",
            gold: "#ffca28",
        },
    ),
    (
        "Aether Dusk",
        PaletteDef {
            mode: "sculk",
            window: "#14161f",
            surface: "#1c1f2b",
            text: "#e8e6f0",
            accent: "#8b7cf6",
            glow: "#c4b5fd",
            gold: "#f5c26b",
        },
    ),
    (
        "Mocha",
        PaletteDef {
            mode: "sculk",
            window: "#1e1e2e",
            surface: "#24273a",
            text: "#cdd6f4",
            accent: "#cba6f7",
            glow: "#f5c2e7",
            gold: "#f9e2af",
        },
    ),
    (
        "Tokyo Night",
        PaletteDef {
            mode: "sculk",
            window: "#16161e",
            surface: "#1f2335",
            text: "#c0caf5",
            accent: "#7aa2f7",
            glow: "#7dcfff",
            gold: "#e0af68",
        },
    ),
    (
        "Rose Pine",
        PaletteDef {
            mode: "sculk",
            window: "#191724",
            surface: "#1f1d2e",
            text: "#e0def4",
            accent: "#ebbcba",
            glow: "#c4a7e7",
            gold: "#f6c177",
        },
    ),
    (
        "Gruvbox",
        PaletteDef {
            mode: "sculk",
            window: "#1d2021",
            surface: "#282828",
            text: "#ebdbb2",
            accent: "#fe8019",
            glow: "#fabd2f",
            gold: "#b8bb26",
        },
    ),
    (
        "Nord",
        PaletteDef {
            mode: "sculk",
            window: "#242933",
            surface: "#2e3440",
            text: "#eceff4",
            accent: "#88c0d0",
            glow: "#8fbcbb",
            gold: "#ebcb8b",
        },
    ),
    (
        "Dracula",
        PaletteDef {
            mode: "sculk",
            window: "#1b1c26",
            surface: "#282a36",
            text: "#f8f8f2",
            accent: "#bd93f9",
            glow: "#ff79c6",
            gold: "#f1fa8c",
        },
    ),
    (
        "Everforest",
        PaletteDef {
            mode: "sculk",
            window: "#1e2326",
            surface: "#272e33",
            text: "#d3c6aa",
            accent: "#a7c080",
            glow: "#83c092",
            gold: "#dbbc7f",
        },
    ),
    (
        "Synthwave",
        PaletteDef {
            mode: "sculk",
            window: "#120b1f",
            surface: "#1d1230",
            text: "#f6e9ff",
            accent: "#ff3cac",
            glow: "#00f0ff",
            gold: "#fede5d",
        },
    ),
    (
        "Matcha Light",
        PaletteDef {
            mode: "light",
            window: "#f1f4ee",
            surface: "#ffffff",
            text: "#1f2a1f",
            accent: "#4f8a5b",
            glow: "#7fb98a",
            gold: "#b7860b",
        },
    ),
    (
        "Paper",
        PaletteDef {
            mode: "light",
            window: "#f6f3ee",
            surface: "#fffdf8",
            text: "#2b2622",
            accent: "#c2410c",
            glow: "#ea7a3f",
            gold: "#a16207",
        },
    ),
];

pub fn palette_by_name(name: &str) -> Option<&'static PaletteDef> {
    PALETTES.iter().find(|(n, _)| *n == name).map(|(_, p)| p)
}

pub fn default_rice() -> Map<String, Value> {
    serde_json::json!({
        "palette": "Sculk",
        "colors": {},
        "glass": 0.82,
        "radius": 10,
        "font_family": "",
        "font_size": 0,
        "density": "cozy",
        "motion": "lively",
        "speed": 1.0,
        "background": "aurora",
        "background_intensity": 0.6,
        "wallpaper": "",
        "wallpaper_dim": 0.55,
        "hover_glow": true,
        "click_ripple": true,
        "page_transitions": true,
        "toasts": true,
        "splash": true,
        "animated_logo": true,
        "cursor_sparkles": false,
        "pause_when_inactive": true
    })
    .as_object()
    .unwrap()
    .clone()
}

pub static PRESETS: LazyLock<HashMap<&'static str, Map<String, Value>>> = LazyLock::new(|| {
    let mut m = HashMap::new();
    let entries: &[(&str, Value)] = &[
        (
            "Sculk Glass",
            serde_json::json!({"palette": "Sculk", "glass": 0.80, "radius": 12, "motion": "lively",
                                "background": "aurora+particles", "background_intensity": 0.6, "density": "cozy"}),
        ),
        (
            "Minimal Zen",
            serde_json::json!({"palette": "Nord", "glass": 1.0, "radius": 6, "motion": "subtle", "background": "none",
                                "density": "comfy", "hover_glow": false, "click_ripple": false, "splash": false}),
        ),
        (
            "Neon Arcade",
            serde_json::json!({"palette": "Synthwave", "glass": 0.72, "radius": 14, "motion": "unhinged",
                                "background": "starfield", "background_intensity": 0.9, "cursor_sparkles": true,
                                "speed": 1.3, "density": "cozy"}),
        ),
        (
            "Cozy Night",
            serde_json::json!({"palette": "Mocha", "glass": 0.86, "radius": 16, "motion": "lively", "background": "aurora",
                                "background_intensity": 0.45, "density": "comfy"}),
        ),
        (
            "Tokyo Terminal",
            serde_json::json!({"palette": "Tokyo Night", "glass": 0.9, "radius": 4, "motion": "subtle",
                                "background": "particles", "background_intensity": 0.35, "density": "compact",
                                "font_family": "JetBrains Mono", "font_size": 10}),
        ),
        (
            "Forest Walk",
            serde_json::json!({"palette": "Everforest", "glass": 0.88, "radius": 12, "motion": "lively",
                                "background": "particles", "background_intensity": 0.5, "density": "comfy"}),
        ),
        (
            "Retro Warm",
            serde_json::json!({"palette": "Gruvbox", "glass": 0.94, "radius": 8, "motion": "lively", "background": "aurora",
                                "background_intensity": 0.35, "density": "cozy"}),
        ),
        (
            "Paper & Ink",
            serde_json::json!({"palette": "Paper", "glass": 1.0, "radius": 10, "motion": "subtle", "background": "none",
                                "density": "comfy"}),
        ),
    ];
    for (k, v) in entries {
        if let Some(obj) = v.as_object() {
            m.insert(*k, obj.clone());
        }
    }
    m
});

// --------------------------------------------------------------------------- helpers

fn parse_hex(c: &str) -> (u8, u8, u8) {
    let trimmed = c.trim().trim_start_matches('#');
    let expanded: String = if trimmed.len() == 3 {
        trimmed
            .chars()
            .flat_map(|ch| [ch, ch])
            .collect()
    } else {
        trimmed.to_string()
    };
    if expanded.len() < 6 {
        return (0, 0, 0);
    }
    let r = u8::from_str_radix(&expanded[0..2], 16).unwrap_or(0);
    let g = u8::from_str_radix(&expanded[2..4], 16).unwrap_or(0);
    let b = u8::from_str_radix(&expanded[4..6], 16).unwrap_or(0);
    (r, g, b)
}

fn to_hex(r: f64, g: f64, b: f64) -> String {
    let clamp = |v: f64| v.round().clamp(0.0, 255.0) as u8;
    format!("#{:02x}{:02x}{:02x}", clamp(r), clamp(g), clamp(b))
}

/// Blend colour `a` towards `b` by `t` (0..1).
pub fn mix(a: &str, b: &str, t: f64) -> String {
    let (ra, ga, ba) = parse_hex(a);
    let (rb, gb, bb) = parse_hex(b);
    to_hex(
        ra as f64 + (rb as f64 - ra as f64) * t,
        ga as f64 + (gb as f64 - ga as f64) * t,
        ba as f64 + (bb as f64 - ba as f64) * t,
    )
}

pub fn rgba(c: &str, alpha: f64) -> String {
    let (r, g, b) = parse_hex(c);
    format!("rgba({}, {}, {}, {:.2})", r, g, b, alpha.clamp(0.0, 1.0))
}

fn same_type_or_num(def: &Value, val: &Value) -> bool {
    match def {
        Value::Bool(_) => val.is_boolean(),
        Value::Number(n) => {
            if n.is_f64() {
                val.is_number()
            } else {
                val.is_i64() || val.is_u64()
            }
        }
        Value::String(_) => val.is_string(),
        Value::Object(_) => val.is_object(),
        Value::Array(_) => val.is_array(),
        Value::Null => val.is_null(),
    }
}

pub fn normalize(rice: Option<&Map<String, Value>>) -> Map<String, Value> {
    let mut out = default_rice();
    if let Some(input) = rice {
        for (k, v) in input {
            if let Some(def) = out.get(k) {
                if same_type_or_num(def, v) {
                    out.insert(k.clone(), v.clone());
                }
            }
        }
    }

    if out
        .get("palette")
        .and_then(|v| v.as_str())
        .is_none_or(|p| palette_by_name(p).is_none())
    {
        out.insert("palette".into(), Value::String("Sculk".into()));
    }

    let clean_colors: Map<String, Value> = out
        .get("colors")
        .and_then(|v| v.as_object())
        .map(|m| {
            m.iter()
                .filter(|(_, v)| v.as_str().is_some_and(|s| s.starts_with('#')))
                .map(|(k, v)| (k.clone(), v.clone()))
                .collect()
        })
        .unwrap_or_default();
    out.insert("colors".into(), Value::Object(clean_colors));

    let clamp_f = |map: &mut Map<String, Value>, key: &str, lo: f64, hi: f64| {
        let v = map
            .get(key)
            .and_then(|x| x.as_f64())
            .unwrap_or(lo)
            .clamp(lo, hi);
        if let Some(num) = serde_json::Number::from_f64(v) {
            map.insert(key.into(), Value::Number(num));
        }
    };
    let clamp_i = |map: &mut Map<String, Value>, key: &str, lo: i64, hi: i64| {
        let v = map
            .get(key)
            .and_then(|x| x.as_i64())
            .unwrap_or(lo)
            .clamp(lo, hi);
        map.insert(key.into(), Value::Number(v.into()));
    };

    clamp_f(&mut out, "glass", 0.35, 1.0);
    clamp_i(&mut out, "radius", 0, 24);
    clamp_i(&mut out, "font_size", 0, 24);
    clamp_f(&mut out, "speed", 0.25, 3.0);
    clamp_f(&mut out, "background_intensity", 0.0, 1.0);
    clamp_f(&mut out, "wallpaper_dim", 0.0, 1.0);

    if out
        .get("motion")
        .and_then(|v| v.as_str())
        .is_none_or(|s| !MOTION_LEVELS.contains(&s))
    {
        out.insert("motion".into(), Value::String("lively".into()));
    }
    if out
        .get("background")
        .and_then(|v| v.as_str())
        .is_none_or(|s| !BACKGROUNDS.contains(&s))
    {
        out.insert("background".into(), Value::String("aurora".into()));
    }
    if out
        .get("density")
        .and_then(|v| v.as_str())
        .is_none_or(|s| !DENSITIES.contains(&s))
    {
        out.insert("density".into(), Value::String("cozy".into()));
    }
    out
}

pub fn apply_preset(rice: &Map<String, Value>, name: &str) -> Map<String, Value> {
    let mut base = default_rice();
    if let Some(preset) = PRESETS.get(name) {
        for (k, v) in preset {
            base.insert(k.clone(), v.clone());
        }
    }
    base.insert(
        "wallpaper".into(),
        rice.get("wallpaper")
            .cloned()
            .unwrap_or_else(|| Value::String(String::new())),
    );
    base.insert(
        "wallpaper_dim".into(),
        rice.get("wallpaper_dim")
            .cloned()
            .unwrap_or_else(|| serde_json::json!(0.55)),
    );
    normalize(Some(&base))
}

pub fn theme_dict(rice: &Map<String, Value>) -> Map<String, Value> {
    let r = normalize(Some(rice));
    let pal_name = r.get("palette").and_then(|v| v.as_str()).unwrap_or("Sculk");
    let pal = palette_by_name(pal_name).unwrap_or_else(|| palette_by_name("Sculk").unwrap());

    let overrides = r.get("colors").and_then(|v| v.as_object());
    let tok = |key: &str, fallback: &str| -> String {
        overrides
            .and_then(|m| m.get(key))
            .and_then(|v| v.as_str())
            .unwrap_or(fallback)
            .to_string()
    };

    let mode = tok("mode", pal.mode);
    let dark = mode != "light";
    let win = tok("window", pal.window);
    let surf = tok("surface", pal.surface);
    let text = tok("text", pal.text);
    let acc = tok("accent", pal.accent);
    let glow = tok("glow", pal.glow);
    let gold = tok("gold", pal.gold);

    let radius = r.get("radius").and_then(|v| v.as_i64()).unwrap_or(10);
    let base_col = mix(&win, &surf, 0.35);
    let sidebar_col = mix(&win, if dark { "#000000" } else { "#ffffff" }, 0.15);
    let button_col = mix(&surf, &text, 0.04);

    let mut t = Map::new();
    t.insert("preset".into(), Value::String(if dark { "sculk" } else { "light" }.into()));
    t.insert("window".into(), Value::String(win.clone()));
    t.insert("base".into(), Value::String(base_col.clone()));
    t.insert("alt".into(), Value::String(mix(&win, &surf, 0.6)));
    t.insert("surface".into(), Value::String(surf.clone()));
    t.insert("sidebar".into(), Value::String(sidebar_col.clone()));
    t.insert("button".into(), Value::String(button_col.clone()));
    t.insert("tooltip".into(), Value::String(surf.clone()));
    t.insert("text".into(), Value::String(text.clone()));
    t.insert("muted".into(), Value::String(mix(&text, &win, 0.35)));
    t.insert("faint".into(), Value::String(mix(&text, &win, 0.55)));
    t.insert("accent".into(), Value::String(acc.clone()));
    t.insert("glow".into(), Value::String(glow));
    t.insert("gold".into(), Value::String(gold));
    t.insert("border".into(), Value::String(mix(&win, &acc, 0.22)));
    t.insert("accent_soft".into(), Value::String(mix(&win, &acc, 0.18)));
    t.insert("highlight".into(), Value::String(mix(&win, &acc, 0.32)));
    t.insert("border_rgba".into(), Value::String(rgba(&acc, 0.20)));
    t.insert("border_strong".into(), Value::String(rgba(&acc, 0.45)));
    t.insert("accent_soft_rgba".into(), Value::String(rgba(&acc, 0.16)));
    t.insert("highlight_rgba".into(), Value::String(rgba(&acc, 0.26)));
    t.insert("button_rgba".into(), Value::String(rgba(&button_col, 0.85)));
    t.insert("radius".into(), Value::String(format!("{}px", radius)));
    t.insert(
        "radius_sm".into(),
        Value::String(format!("{}px", (radius - 2).max(0))),
    );
    t.insert("radius_lg".into(), Value::String(format!("{}px", radius + 2)));
    t.insert(
        "font_family".into(),
        r.get("font_family")
            .cloned()
            .unwrap_or_else(|| Value::String(String::new())),
    );
    t.insert(
        "font_size".into(),
        r.get("font_size")
            .cloned()
            .unwrap_or_else(|| Value::Number(0.into())),
    );
    t.insert(
        "density".into(),
        r.get("density")
            .cloned()
            .unwrap_or_else(|| Value::String("cozy".into())),
    );

    if !dark {
        t.insert("window_rgba".into(), Value::String(rgba(&win, 0.96)));
        t.insert("base_rgba".into(), Value::String(rgba(&base_col, 0.96)));
        t.insert("surface_rgba".into(), Value::String(rgba(&surf, 0.97)));
        t.insert("sidebar_rgba".into(), Value::String(rgba(&sidebar_col, 0.95)));
    }
    t
}

pub fn is_dark(rice: &Map<String, Value>) -> bool {
    let r = normalize(Some(rice));
    let pal = r.get("palette").and_then(|v| v.as_str()).unwrap_or("Sculk");
    palette_by_name(pal).is_none_or(|p| p.mode != "light")
}

pub fn extra_qss(tokens: &Map<String, Value>) -> String {
    let mut out = Vec::new();
    let fam = tokens
        .get("font_family")
        .and_then(|v| v.as_str())
        .unwrap_or("");
    let size = tokens
        .get("font_size")
        .and_then(|v| v.as_i64())
        .unwrap_or(0);
    if !fam.is_empty() || size > 0 {
        let mut bits = Vec::new();
        if !fam.is_empty() {
            bits.push(format!("font-family: \"{}\"", fam));
        }
        if size > 0 {
            bits.push(format!("font-size: {}pt", size));
        }
        out.push(format!("QWidget {{ {}; }}", bits.join("; ")));
    }
    let density = tokens
        .get("density")
        .and_then(|v| v.as_str())
        .unwrap_or("cozy");
    let pad = match density {
        "compact" => (2, 3),
        "comfy" => (7, 10),
        _ => (4, 6),
    };
    out.push(format!(
        "QListView::item, QTreeView::item {{ padding: {}px {}px; }}",
        pad.0, pad.1
    ));
    out.push(format!(
        "#Sidebar::item {{ padding: {}px {}px; }}",
        pad.0 + 1,
        pad.1
    ));
    out.push(format!(
        "QMenu::item {{ padding: {}px 26px {}px 12px; }}",
        pad.0 + 3,
        pad.0 + 3
    ));
    format!("\n/* rice */\n{}\n", out.join("\n"))
}

pub fn export_json(rice: &Map<String, Value>) -> String {
    let payload = serde_json::json!({
        "aether_rice": 1,
        "rice": Value::Object(normalize(Some(rice))),
    });
    format!(
        "{}\n",
        serde_json::to_string_pretty(&payload).unwrap_or_default()
    )
}

pub fn import_json(text: &str) -> Result<Map<String, Value>, String> {
    let data: Value = serde_json::from_str(text).map_err(|e| e.to_string())?;
    let obj = data
        .as_object()
        .ok_or_else(|| "not an Aether rice file".to_string())?;
    let inner = if let Some(r) = obj.get("rice") {
        r.as_object()
            .ok_or_else(|| "not an Aether rice file".to_string())?
    } else {
        obj
    };
    Ok(normalize(Some(inner)))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_rice_normalize_and_theme() {
        let mut raw = Map::new();
        raw.insert("palette".into(), Value::String("Unknown".into()));
        raw.insert("glass".into(), serde_json::json!(0.1));
        raw.insert("radius".into(), serde_json::json!(99));
        let norm = normalize(Some(&raw));
        assert_eq!(norm["palette"], "Sculk");
        assert_eq!(norm["glass"], 0.35);
        assert_eq!(norm["radius"], 24);

        let tokens = theme_dict(&norm);
        assert_eq!(tokens["preset"], "sculk");
        assert_eq!(tokens["radius"], "24px");
    }

    #[test]
    fn test_rice_export_import() {
        let r = apply_preset(&default_rice(), "Neon Arcade");
        let json = export_json(&r);
        let imported = import_json(&json).unwrap();
        assert_eq!(imported["palette"], "Synthwave");
        assert_eq!(imported["motion"], "unhinged");
    }
}
