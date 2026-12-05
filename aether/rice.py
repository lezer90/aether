"""Ricing model: palettes, full presets, and how a rice becomes theme tokens.

Everything the Rice Studio edits lives in one dict, ``config["rice"]``. From it we derive
``config["theme"]`` (colour/radius/font tokens the stylesheet understands) and the motion
settings read by :mod:`aether.ui.motion`. No Qt in here, so it is easy to test.
"""

from __future__ import annotations

import copy
import json
from typing import Any

# --------------------------------------------------------------------------- palettes
# Each palette: base mode ("sculk" = dark glass, "light") + the tokens it overrides.
# Missing tokens are derived in ``theme_dict``.

PALETTES: dict[str, dict[str, str]] = {
    "Sculk": {"mode": "sculk", "window": "#0a0e14", "surface": "#121820", "text": "#e6edf3",
              "accent": "#00bcd4", "glow": "#80d8ff", "gold": "#ffca28"},
    "Aether Dusk": {"mode": "sculk", "window": "#14161f", "surface": "#1c1f2b", "text": "#e8e6f0",
                    "accent": "#8b7cf6", "glow": "#c4b5fd", "gold": "#f5c26b"},
    "Mocha": {"mode": "sculk", "window": "#1e1e2e", "surface": "#24273a", "text": "#cdd6f4",
              "accent": "#cba6f7", "glow": "#f5c2e7", "gold": "#f9e2af"},
    "Tokyo Night": {"mode": "sculk", "window": "#16161e", "surface": "#1f2335", "text": "#c0caf5",
                    "accent": "#7aa2f7", "glow": "#7dcfff", "gold": "#e0af68"},
    "Rose Pine": {"mode": "sculk", "window": "#191724", "surface": "#1f1d2e", "text": "#e0def4",
                  "accent": "#ebbcba", "glow": "#c4a7e7", "gold": "#f6c177"},
    "Gruvbox": {"mode": "sculk", "window": "#1d2021", "surface": "#282828", "text": "#ebdbb2",
                "accent": "#fe8019", "glow": "#fabd2f", "gold": "#b8bb26"},
    "Nord": {"mode": "sculk", "window": "#242933", "surface": "#2e3440", "text": "#eceff4",
             "accent": "#88c0d0", "glow": "#8fbcbb", "gold": "#ebcb8b"},
    "Dracula": {"mode": "sculk", "window": "#1b1c26", "surface": "#282a36", "text": "#f8f8f2",
                "accent": "#bd93f9", "glow": "#ff79c6", "gold": "#f1fa8c"},
    "Everforest": {"mode": "sculk", "window": "#1e2326", "surface": "#272e33", "text": "#d3c6aa",
                   "accent": "#a7c080", "glow": "#83c092", "gold": "#dbbc7f"},
    "Synthwave": {"mode": "sculk", "window": "#120b1f", "surface": "#1d1230", "text": "#f6e9ff",
                  "accent": "#ff3cac", "glow": "#00f0ff", "gold": "#fede5d"},
    "Matcha Light": {"mode": "light", "window": "#f1f4ee", "surface": "#ffffff", "text": "#1f2a1f",
                     "accent": "#4f8a5b", "glow": "#7fb98a", "gold": "#b7860b"},
    "Paper": {"mode": "light", "window": "#f6f3ee", "surface": "#fffdf8", "text": "#2b2622",
              "accent": "#c2410c", "glow": "#ea7a3f", "gold": "#a16207"},
}

MOTION_LEVELS = ["off", "subtle", "lively", "unhinged"]
BACKGROUNDS = ["none", "aurora", "particles", "aurora+particles", "starfield"]
DENSITIES = ["compact", "cozy", "comfy"]

DEFAULT_RICE: dict[str, Any] = {
    "palette": "Sculk",
    "colors": {},                 # per-token overrides on top of the palette (accent, glow, ...)
    "glass": 0.82,                # window translucency (dark modes)
    "radius": 10,                 # px, corner roundness
    "font_family": "",            # empty = system font
    "font_size": 0,               # 0 = system size (pt)
    "density": "cozy",
    "motion": "lively",           # off | subtle | lively | unhinged
    "speed": 1.0,                 # animation speed multiplier (0.5 slow ... 2 fast)
    "background": "aurora",       # see BACKGROUNDS
    "background_intensity": 0.6,  # 0..1
    "wallpaper": "",              # image path shown behind everything
    "wallpaper_dim": 0.55,        # 0..1
    "hover_glow": True,
    "click_ripple": True,
    "page_transitions": True,
    "toasts": True,
    "splash": True,
    "animated_logo": True,
    "cursor_sparkles": False,
    "pause_when_inactive": True,  # freeze ambient effects when the window is not focused
}

# Full presets: a whole look in one click (palette + shape + type + motion).
PRESETS: dict[str, dict[str, Any]] = {
    "Sculk Glass": {"palette": "Sculk", "glass": 0.80, "radius": 12, "motion": "lively",
                    "background": "aurora+particles", "background_intensity": 0.6, "density": "cozy"},
    "Minimal Zen": {"palette": "Nord", "glass": 1.0, "radius": 6, "motion": "subtle", "background": "none",
                    "density": "comfy", "hover_glow": False, "click_ripple": False, "splash": False},
    "Neon Arcade": {"palette": "Synthwave", "glass": 0.72, "radius": 14, "motion": "unhinged",
                    "background": "starfield", "background_intensity": 0.9, "cursor_sparkles": True,
                    "speed": 1.3, "density": "cozy"},
    "Cozy Night": {"palette": "Mocha", "glass": 0.86, "radius": 16, "motion": "lively", "background": "aurora",
                   "background_intensity": 0.45, "density": "comfy"},
    "Tokyo Terminal": {"palette": "Tokyo Night", "glass": 0.9, "radius": 4, "motion": "subtle",
                       "background": "particles", "background_intensity": 0.35, "density": "compact",
                       "font_family": "JetBrains Mono", "font_size": 10},
    "Forest Walk": {"palette": "Everforest", "glass": 0.88, "radius": 12, "motion": "lively",
                    "background": "particles", "background_intensity": 0.5, "density": "comfy"},
    "Retro Warm": {"palette": "Gruvbox", "glass": 0.94, "radius": 8, "motion": "lively", "background": "aurora",
                   "background_intensity": 0.35, "density": "cozy"},
    "Paper & Ink": {"palette": "Paper", "glass": 1.0, "radius": 10, "motion": "subtle", "background": "none",
                    "density": "comfy"},
}


# --------------------------------------------------------------------------- helpers

def _hex(c: str) -> tuple[int, int, int]:
    c = c.strip().lstrip("#")
    if len(c) == 3:
        c = "".join(ch * 2 for ch in c)
    try:
        return int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)
    except (ValueError, IndexError):
        return 0, 0, 0


def _to_hex(rgb: tuple[float, float, float]) -> str:
    return "#{:02x}{:02x}{:02x}".format(*(max(0, min(255, round(v))) for v in rgb))


def mix(a: str, b: str, t: float) -> str:
    """Blend colour ``a`` towards ``b`` by ``t`` (0..1)."""
    ra, rb = _hex(a), _hex(b)
    return _to_hex(tuple(x + (y - x) * t for x, y in zip(ra, rb)))


def rgba(c: str, alpha: float) -> str:
    r, g, b = _hex(c)
    return f"rgba({r}, {g}, {b}, {max(0.0, min(1.0, alpha)):.2f})"


def normalize(rice: dict[str, Any] | None) -> dict[str, Any]:
    """Fill in defaults and clamp values so a hand-edited or imported rice can never crash the UI."""
    out = copy.deepcopy(DEFAULT_RICE)
    for k, v in (rice or {}).items():
        if k in out and (isinstance(v, type(out[k])) or (isinstance(out[k], float) and isinstance(v, int))):
            out[k] = v
    if out["palette"] not in PALETTES:
        out["palette"] = DEFAULT_RICE["palette"]
    out["colors"] = {k: v for k, v in out["colors"].items()
                     if isinstance(k, str) and isinstance(v, str) and v.startswith("#")}
    out["glass"] = max(0.35, min(1.0, float(out["glass"])))
    out["radius"] = max(0, min(24, int(out["radius"])))
    out["font_size"] = max(0, min(24, int(out["font_size"])))
    out["speed"] = max(0.25, min(3.0, float(out["speed"])))
    out["background_intensity"] = max(0.0, min(1.0, float(out["background_intensity"])))
    out["wallpaper_dim"] = max(0.0, min(1.0, float(out["wallpaper_dim"])))
    if out["motion"] not in MOTION_LEVELS:
        out["motion"] = DEFAULT_RICE["motion"]
    if out["background"] not in BACKGROUNDS:
        out["background"] = DEFAULT_RICE["background"]
    if out["density"] not in DENSITIES:
        out["density"] = DEFAULT_RICE["density"]
    return out


def apply_preset(rice: dict[str, Any], name: str) -> dict[str, Any]:
    """Return ``rice`` with a full preset applied (unlisted keys go back to defaults, colours reset)."""
    base = copy.deepcopy(DEFAULT_RICE)
    base.update(copy.deepcopy(PRESETS.get(name, {})))
    base["wallpaper"] = rice.get("wallpaper", "")   # keep the user's wallpaper
    base["wallpaper_dim"] = rice.get("wallpaper_dim", DEFAULT_RICE["wallpaper_dim"])
    return normalize(base)


def theme_dict(rice: dict[str, Any]) -> dict[str, Any]:
    """Derive the full token dict consumed by :func:`aether.ui.theme.colors` / ``stylesheet``."""
    r = normalize(rice)
    p = dict(PALETTES[r["palette"]])
    p.update(r["colors"])
    dark = p.get("mode", "sculk") != "light"
    win, surf, text, acc, glow = p["window"], p["surface"], p["text"], p["accent"], p["glow"]
    t: dict[str, Any] = {
        "preset": "sculk" if dark else "light",
        "window": win, "base": mix(win, surf, 0.35), "alt": mix(win, surf, 0.6), "surface": surf,
        "sidebar": mix(win, "#000000" if dark else "#ffffff", 0.15),
        "button": mix(surf, text, 0.04),
        "tooltip": surf,
        "text": text, "muted": mix(text, win, 0.35), "faint": mix(text, win, 0.55),
        "accent": acc, "glow": glow, "gold": p.get("gold", "#ffca28"),
        "border": mix(win, acc, 0.22),
        "accent_soft": mix(win, acc, 0.18), "highlight": mix(win, acc, 0.32),
        "border_rgba": rgba(acc, 0.20), "border_strong": rgba(acc, 0.45),
        "accent_soft_rgba": rgba(acc, 0.16), "highlight_rgba": rgba(acc, 0.26),
        "button_rgba": rgba(mix(surf, text, 0.04), 0.85),
        "radius": f"{r['radius']}px", "radius_sm": f"{max(0, r['radius'] - 2)}px",
        "radius_lg": f"{r['radius'] + 2}px",
        # non-colour tokens used by the rice part of the stylesheet
        "font_family": r["font_family"], "font_size": r["font_size"], "density": r["density"],
    }
    if not dark:
        t.update({"window_rgba": rgba(win, 0.96), "base_rgba": rgba(t["base"], 0.96),
                  "surface_rgba": rgba(surf, 0.97), "sidebar_rgba": rgba(t["sidebar"], 0.95)})
    return t


def is_dark(rice: dict[str, Any]) -> bool:
    return PALETTES[normalize(rice)["palette"]].get("mode", "sculk") != "light"


def extra_qss(tokens: dict[str, Any]) -> str:
    """Font and spacing rules appended to the generated stylesheet."""
    out = []
    fam, size = tokens.get("font_family") or "", int(tokens.get("font_size") or 0)
    if fam or size:
        bits = []
        if fam:
            bits.append(f'font-family: "{fam}"')
        if size:
            bits.append(f"font-size: {size}pt")
        out.append("QWidget { " + "; ".join(bits) + "; }")
    pad = {"compact": (2, 3), "cozy": (4, 6), "comfy": (7, 10)}.get(tokens.get("density", "cozy"), (4, 6))
    out.append(f"QListView::item, QTreeView::item {{ padding: {pad[0]}px {pad[1]}px; }}")
    out.append(f"#Sidebar::item {{ padding: {pad[0] + 1}px {pad[1]}px; }}")
    out.append(f"QMenu::item {{ padding: {pad[0] + 3}px 26px {pad[0] + 3}px 12px; }}")
    return "\n/* rice */\n" + "\n".join(out) + "\n"


def export_json(rice: dict[str, Any]) -> str:
    return json.dumps({"aether_rice": 1, "rice": normalize(rice)}, indent=2) + "\n"


def import_json(text: str) -> dict[str, Any]:
    data = json.loads(text)
    if isinstance(data, dict) and "rice" in data:
        data = data["rice"]
    if not isinstance(data, dict):
        raise ValueError("not an Aether rice file")
    return normalize(data)
