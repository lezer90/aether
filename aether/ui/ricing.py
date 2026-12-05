"""Rice Studio: rice Aether from a GUI, with live preview. No config files needed."""

from __future__ import annotations

import copy
import os

from PyQt6.QtCore import QRectF, QSize, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QFont, QPainter, QPen
from PyQt6.QtWidgets import (
    QCheckBox,
    QColorDialog,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFontComboBox,
    QFormLayout,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSlider,
    QSpinBox,
    QTabWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from aether import rice as rice_mod


def _hint(text: str) -> QLabel:
    lbl = QLabel(text)
    lbl.setObjectName("Hint")
    lbl.setWordWrap(True)
    return lbl


class Swatch(QToolButton):
    """A palette/preset card: colour strip + name. Paints itself so it looks the same in every theme."""

    def __init__(self, name: str, colors: list[str], parent=None):
        super().__init__(parent)
        self.name = name
        self.colors = colors
        self.setCheckable(True)
        self.setAutoExclusive(True)
        self.setFixedSize(QSize(138, 74))
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip(name)

    def paintEvent(self, _ev) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect()).adjusted(2, 2, -2, -2)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(self.colors[0]))
        p.drawRoundedRect(r, 10, 10)
        n = len(self.colors) - 1
        w = (r.width() - 20) / max(1, n)
        for i, c in enumerate(self.colors[1:]):
            p.setBrush(QColor(c))
            p.drawRoundedRect(QRectF(r.left() + 10 + i * w, r.top() + 10, w - 4, 22), 5, 5)
        p.setPen(QColor(self.colors[2] if len(self.colors) > 2 else "#ffffff"))
        f = p.font()
        f.setWeight(QFont.Weight.DemiBold)
        p.setFont(f)
        p.drawText(r.adjusted(10, 36, -6, -4), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, self.name)
        if self.isChecked() or self.underMouse():
            p.setPen(QPen(QColor(self.colors[3] if len(self.colors) > 3 else "#00bcd4"),
                          2.5 if self.isChecked() else 1.2))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRoundedRect(r, 10, 10)
        p.end()


class ColorButton(QPushButton):
    picked = pyqtSignal(str, str)   # token, "#rrggbb" ("" = reset)

    def __init__(self, token: str, label: str, parent=None):
        super().__init__(parent)
        self.token = token
        self.label = label
        self.value = ""
        self.setFixedHeight(30)
        self.clicked.connect(self._pick)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(lambda _p: self.picked.emit(self.token, ""))
        self.setToolTip("Click to choose · right-click to reset to the palette colour")

    def set_value(self, value: str) -> None:
        self.value = value
        fg = "#000000" if QColor(value).lightness() > 140 else "#ffffff"
        self.setText(f"{self.label}  {value}")
        self.setStyleSheet(f"QPushButton {{ background: {value}; color: {fg}; border-radius: 6px; }}")

    def _pick(self) -> None:
        c = QColorDialog.getColor(QColor(self.value), self, f"Choose {self.label}")
        if c.isValid():
            self.picked.emit(self.token, c.name())


def _slider(lo: int, hi: int, value: int) -> QSlider:
    s = QSlider(Qt.Orientation.Horizontal)
    s.setRange(lo, hi)
    s.setValue(value)
    return s


class RiceStudio(QDialog):
    """Every change is applied live through ``preview``; Cancel restores what you had."""

    preview = pyqtSignal(dict)

    def __init__(self, rice: dict, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Rice Studio")
        self.original = rice_mod.normalize(rice)
        self.rice = copy.deepcopy(self.original)
        self._loading = False
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(90)
        self._timer.timeout.connect(lambda: self.preview.emit(copy.deepcopy(self.rice)))

        outer = QVBoxLayout(self)
        head = QLabel("Rice Studio")
        f = head.font()
        f.setPointSizeF(f.pointSizeF() * 1.5)
        f.setWeight(QFont.Weight.DemiBold)
        head.setFont(f)
        outer.addWidget(head)
        outer.addWidget(_hint("Changes show up immediately. OK keeps them, Cancel puts everything back."))
        tabs = QTabWidget()
        outer.addWidget(tabs, 1)
        tabs.addTab(self._scroll(self._presets_page()), "Presets")
        tabs.addTab(self._scroll(self._colors_page()), "Colors")
        tabs.addTab(self._scroll(self._shape_page()), "Shape & Type")
        tabs.addTab(self._scroll(self._motion_page()), "Motion")
        tabs.addTab(self._scroll(self._background_page()), "Background")

        bottom = QHBoxLayout()
        for text, fn in (("Import…", self._import), ("Export…", self._export), ("Reset", self._reset)):
            b = QPushButton(text)
            b.clicked.connect(fn)
            bottom.addWidget(b)
        bottom.addStretch(1)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        bottom.addWidget(bb)
        outer.addLayout(bottom)
        self.resize(720, 640)
        self._load()

    # ------------------------------------------------------------------ pages
    @staticmethod
    def _scroll(w: QWidget) -> QScrollArea:
        sa = QScrollArea()
        sa.setWidgetResizable(True)
        sa.setFrameShape(QScrollArea.Shape.NoFrame)
        sa.setWidget(w)
        return sa

    def _grid(self, items: dict, colors_of, cols: int = 4) -> tuple[QWidget, dict[str, Swatch]]:
        w = QWidget()
        g = QGridLayout(w)
        g.setSpacing(8)
        out = {}
        for i, (name, data) in enumerate(items.items()):
            s = Swatch(name, colors_of(data))
            out[name] = s
            g.addWidget(s, i // cols, i % cols)
        return w, out

    def _presets_page(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.addWidget(QLabel("<b>Full looks</b> — colours, shape, fonts and motion in one click"))

        def preset_colors(d):
            p = rice_mod.PALETTES[d["palette"]]
            return [p["window"], p["surface"], p["text"], p["accent"], p["glow"], p["gold"]]
        grid, self.preset_cards = self._grid(rice_mod.PRESETS, preset_colors)
        for name, card in self.preset_cards.items():
            card.setAutoExclusive(False)
            card.setCheckable(False)
            card.clicked.connect(lambda _=False, n=name: self._apply_preset(n))
        lay.addWidget(grid)
        lay.addSpacing(10)
        lay.addWidget(QLabel("<b>Colour palettes</b> — keeps your shape and motion settings"))

        def pal_colors(p):
            return [p["window"], p["surface"], p["text"], p["accent"], p["glow"], p["gold"]]
        grid2, self.palette_cards = self._grid(rice_mod.PALETTES, pal_colors)
        for name, card in self.palette_cards.items():
            card.clicked.connect(lambda _=False, n=name: self._set("palette", n, reset_colors=True))
        lay.addWidget(grid2)
        lay.addStretch(1)
        return w

    def _colors_page(self) -> QWidget:
        w = QWidget()
        form = QFormLayout(w)
        form.addRow(_hint("Fine-tune single colours on top of the palette. Right-click a colour to reset it."))
        self.color_buttons: dict[str, ColorButton] = {}
        for token, label in (("accent", "Accent"), ("glow", "Glow / highlight"), ("gold", "Secondary accent"),
                             ("window", "Background"), ("surface", "Cards & menus"), ("text", "Text")):
            b = ColorButton(token, label)
            b.picked.connect(self._color_picked)
            self.color_buttons[token] = b
            form.addRow(label + ":", b)
        return w

    def _shape_page(self) -> QWidget:
        w = QWidget()
        form = QFormLayout(w)
        self.glass = _slider(35, 100, 82)
        self.glass.valueChanged.connect(lambda v: self._set("glass", v / 100))
        form.addRow("Glass opacity:", self.glass)
        form.addRow("", _hint("Lower = more see-through. Needs a compositor with transparency (Hyprland, KDE, …)."))
        self.radius = _slider(0, 24, 10)
        self.radius.valueChanged.connect(lambda v: self._set("radius", v))
        form.addRow("Corner roundness:", self.radius)
        self.density = QComboBox()
        self.density.addItems(["Compact", "Cozy", "Comfy"])
        self.density.currentIndexChanged.connect(lambda i: self._set("density", rice_mod.DENSITIES[i]))
        form.addRow("Spacing:", self.density)
        self.font_box = QFontComboBox()
        self.font_default = QCheckBox("Use the system font")
        self.font_default.toggled.connect(self._font_changed)
        self.font_box.currentFontChanged.connect(lambda _f: self._font_changed())
        form.addRow("Font:", self.font_box)
        form.addRow("", self.font_default)
        self.font_size = QSpinBox()
        self.font_size.setRange(0, 24)
        self.font_size.setSpecialValueText("System size")
        self.font_size.setSuffix(" pt")
        self.font_size.valueChanged.connect(lambda v: self._set("font_size", v))
        form.addRow("Font size:", self.font_size)
        return w

    def _motion_page(self) -> QWidget:
        w = QWidget()
        form = QFormLayout(w)
        self.motion = QComboBox()
        self.motion.addItems(["Off — no animation at all", "Subtle", "Lively", "Unhinged — everything moves"])
        self.motion.currentIndexChanged.connect(lambda i: self._set("motion", rice_mod.MOTION_LEVELS[i]))
        form.addRow("Amount of motion:", self.motion)
        self.speed = _slider(25, 300, 100)
        self.speed.valueChanged.connect(lambda v: self._set("speed", v / 100))
        form.addRow("Animation speed:", self.speed)
        self.toggles: dict[str, QCheckBox] = {}
        for key, label in (("page_transitions", "Slide between folders and fade between tabs"),
                           ("hover_glow", "Buttons glow when hovered"),
                           ("click_ripple", "Ripple where you click"),
                           ("toasts", "Pop-up notifications"),
                           ("animated_logo", "Animated logo (spins faster while copying)"),
                           ("splash", "Startup animation"),
                           ("cursor_sparkles", "Sparkles follow the cursor"),
                           ("pause_when_inactive", "Pause background animation when Aether is not focused")):
            cb = QCheckBox(label)
            cb.toggled.connect(lambda on, k=key: self._set(k, on))
            self.toggles[key] = cb
            form.addRow("", cb)
        return w

    def _background_page(self) -> QWidget:
        w = QWidget()
        form = QFormLayout(w)
        self.bg = QComboBox()
        self.bg.addItems(["None", "Aurora", "Floating particles", "Aurora + particles", "Starfield"])
        self.bg.currentIndexChanged.connect(lambda i: self._set("background", rice_mod.BACKGROUNDS[i]))
        form.addRow("Animated background:", self.bg)
        self.intensity = _slider(0, 100, 60)
        self.intensity.valueChanged.connect(lambda v: self._set("background_intensity", v / 100))
        form.addRow("Intensity:", self.intensity)
        row = QHBoxLayout()
        self.wall_label = QLabel()
        self.wall_label.setObjectName("Hint")
        pick = QPushButton("Choose…")
        clear = QPushButton("Remove")
        pick.clicked.connect(self._pick_wallpaper)
        clear.clicked.connect(lambda: self._set("wallpaper", ""))
        row.addWidget(self.wall_label, 1)
        row.addWidget(pick)
        row.addWidget(clear)
        form.addRow("Wallpaper:", row)
        self.dim = _slider(0, 100, 55)
        self.dim.valueChanged.connect(lambda v: self._set("wallpaper_dim", v / 100))
        form.addRow("Wallpaper dimming:", self.dim)
        form.addRow("", _hint("The background shows through the see-through parts of the window, so lower the "
                              "glass opacity on the Shape page to see more of it."))
        return w

    # ------------------------------------------------------------------ state
    def _load(self) -> None:
        self._loading = True
        r = self.rice
        tokens = rice_mod.theme_dict(r)
        for name, card in self.palette_cards.items():
            card.setChecked(name == r["palette"])
        for token, b in self.color_buttons.items():
            b.set_value(tokens[token])
        self.glass.setValue(int(r["glass"] * 100))
        self.radius.setValue(r["radius"])
        self.density.setCurrentIndex(rice_mod.DENSITIES.index(r["density"]))
        self.font_default.setChecked(not r["font_family"])
        self.font_box.setEnabled(bool(r["font_family"]))
        if r["font_family"]:
            self.font_box.setCurrentFont(QFont(r["font_family"]))
        self.font_size.setValue(r["font_size"])
        self.motion.setCurrentIndex(rice_mod.MOTION_LEVELS.index(r["motion"]))
        self.speed.setValue(int(r["speed"] * 100))
        for k, cb in self.toggles.items():
            cb.setChecked(bool(r[k]))
        self.bg.setCurrentIndex(rice_mod.BACKGROUNDS.index(r["background"]))
        self.intensity.setValue(int(r["background_intensity"] * 100))
        self.wall_label.setText(os.path.basename(r["wallpaper"]) if r["wallpaper"] else "No wallpaper")
        self.dim.setValue(int(r["wallpaper_dim"] * 100))
        self._loading = False

    def _set(self, key: str, value, reset_colors: bool = False) -> None:
        if self._loading:
            return
        self.rice[key] = value
        if reset_colors:
            self.rice["colors"] = {}
        self.rice = rice_mod.normalize(self.rice)
        if key in ("palette", "wallpaper"):
            self._load()
        self._timer.start()

    def _color_picked(self, token: str, value: str) -> None:
        colors = dict(self.rice["colors"])
        if value:
            colors[token] = value
        else:
            colors.pop(token, None)
        self.rice["colors"] = colors
        self._load()
        self._timer.start()

    def _font_changed(self) -> None:
        if self._loading:
            return
        use_sys = self.font_default.isChecked()
        self.font_box.setEnabled(not use_sys)
        self._set("font_family", "" if use_sys else self.font_box.currentFont().family())

    def _apply_preset(self, name: str) -> None:
        self.rice = rice_mod.apply_preset(self.rice, name)
        self._load()
        self._timer.start()

    def _pick_wallpaper(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Choose Wallpaper", os.path.expanduser("~/Pictures"),
                                              "Images (*.png *.jpg *.jpeg *.webp *.bmp)")
        if path:
            self._set("wallpaper", path)

    def _reset(self) -> None:
        self.rice = rice_mod.normalize({})
        self._load()
        self._timer.start()

    def _import(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Import Rice", os.path.expanduser("~"), "Aether rice (*.json)")
        if not path:
            return
        try:
            with open(path, encoding="utf-8") as fh:
                self.rice = rice_mod.import_json(fh.read())
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "Import Rice", f"Could not read that file:\n{exc}")
            return
        self._load()
        self._timer.start()

    def _export(self) -> None:
        path, _ = QFileDialog.getSaveFileName(self, "Export Rice", os.path.expanduser("~/my-aether-rice.json"),
                                              "Aether rice (*.json)")
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(rice_mod.export_json(self.rice))
        except OSError as exc:
            QMessageBox.warning(self, "Export Rice", str(exc))

    def reject(self) -> None:
        self.preview.emit(copy.deepcopy(self.original))
        super().reject()

    def result_rice(self) -> dict:
        return copy.deepcopy(self.rice)
