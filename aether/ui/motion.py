"""Aether's motion & eye-candy engine.

Everything here is decoration: ambient backgrounds, page transitions, ripples, glows,
toasts, a startup splash, an animated logo and cursor sparkles. All of it is driven by the
``rice`` settings (see :mod:`aether.rice`) and can be turned off as a whole with motion "off".

Design rules that keep it cheap:
* overlays are plain child widgets that ignore the mouse; no QGraphicsEffect on big views
* ambient effects tick at ~30 fps and pause while the window is not focused
* every animation's duration goes through :func:`dur`, so speed/level apply everywhere
"""

from __future__ import annotations

import math
import os
import random
import time

from PyQt6.QtCore import (
    QEasingCurve,
    QEvent,
    QObject,
    QPoint,
    QPointF,
    QPropertyAnimation,
    QRect,
    QRectF,
    Qt,
    QTimer,
    QVariantAnimation,
)
from PyQt6.QtGui import QBrush, QColor, QFont, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap, QRadialGradient
from PyQt6.QtWidgets import QAbstractButton, QApplication, QGraphicsDropShadowEffect, QLabel, QMenu, QWidget

from aether import rice as rice_mod

_STATE: dict = {"rice": rice_mod.normalize({}), "tokens": rice_mod.theme_dict({})}


def configure(rice: dict) -> None:
    _STATE["rice"] = rice_mod.normalize(rice)
    _STATE["tokens"] = rice_mod.theme_dict(_STATE["rice"])


def r(key: str):
    return _STATE["rice"][key]


def color(token: str, alpha: float | None = None) -> QColor:
    c = QColor(_STATE["tokens"].get(token, "#00bcd4"))
    if alpha is not None:
        c.setAlphaF(max(0.0, min(1.0, alpha)))
    return c


def level() -> int:
    return rice_mod.MOTION_LEVELS.index(r("motion"))


def enabled(flag: str | None = None) -> bool:
    return level() > 0 and (flag is None or bool(r(flag)))


def dur(ms: float) -> int:
    """Scale a base duration by the motion level and the speed slider."""
    if level() == 0:
        return 0
    factor = {1: 0.75, 2: 1.0, 3: 1.35}[level()]
    return max(1, int(ms * factor / r("speed")))


def easing(kind: str = "out") -> QEasingCurve:
    lv = level()
    if kind == "bounce":
        return QEasingCurve(QEasingCurve.Type.OutBack if lv >= 2 else QEasingCurve.Type.OutCubic)
    if kind == "spring" and lv == 3:
        c = QEasingCurve(QEasingCurve.Type.OutElastic)
        c.setAmplitude(0.9)
        c.setPeriod(0.45)
        return c
    return QEasingCurve(QEasingCurve.Type.OutCubic if lv < 3 else QEasingCurve.Type.OutQuint)


def _overlay(widget: QWidget, parent: QWidget) -> None:
    widget.setParent(parent)
    widget.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
    widget.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
    widget.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
    widget.setFocusPolicy(Qt.FocusPolicy.NoFocus)


# =========================================================================== ambient background


class Ambient(QWidget):
    """Wallpaper + aurora blobs + drifting particles / starfield, painted behind the UI."""

    def __init__(self, host: QWidget):
        super().__init__(host)
        _overlay(self, host)
        self.host = host
        self.t0 = time.monotonic()
        self.particles: list[list[float]] = []
        self.stars: list[list[float]] = []
        self._wall_path = ""
        self._wall: QPixmap | None = None
        self._wall_scaled: QPixmap | None = None
        self.timer = QTimer(self)
        self.timer.setInterval(33)
        self.timer.timeout.connect(self.update)
        host.installEventFilter(self)
        self.lower()
        self.setGeometry(host.rect())
        self.reconfigure()

    def reconfigure(self) -> None:
        bg = r("background")
        animated = level() > 0 and bg != "none"
        if r("wallpaper") != self._wall_path:
            self._wall_path = r("wallpaper")
            pm = QPixmap(self._wall_path) if self._wall_path and os.path.exists(self._wall_path) else None
            self._wall = pm if pm is not None and not pm.isNull() else None
            self._wall_scaled = None
        n = int(26 + 70 * r("background_intensity")) if "particles" in bg else 0
        self.particles = [self._new_particle(random.random()) for _ in range(n)]
        self.stars = [self._new_star() for _ in range(int(60 + 160 * r("background_intensity")))] \
            if bg == "starfield" else []
        self.setVisible(bool(self._wall) or bg != "none")
        self.set_running(animated)
        self.update()

    def set_running(self, run: bool) -> None:
        run = run and level() > 0 and r("background") != "none"
        if run and not self.timer.isActive():
            self.timer.start()
        elif not run:
            self.timer.stop()

    @staticmethod
    def _new_particle(y: float | None = None) -> list[float]:
        # x, y (0..1), size, speed, phase, hue-mix
        return [random.random(), 1.05 if y is None else y, random.uniform(1.0, 3.2),
                random.uniform(0.015, 0.05), random.uniform(0, math.tau), random.random()]

    @staticmethod
    def _new_star() -> list[float]:
        a = random.uniform(0, math.tau)
        return [a, random.uniform(0.0, 0.2), random.uniform(0.2, 1.0)]  # angle, dist, speed

    def eventFilter(self, obj, ev) -> bool:  # noqa: N802
        if obj is self.host and ev.type() == QEvent.Type.Resize:
            self.setGeometry(self.host.rect())
            self._wall_scaled = None
            self.lower()
        return False

    def paintEvent(self, _ev) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()
        t = (time.monotonic() - self.t0) * r("speed")
        if self._wall is not None:
            if self._wall_scaled is None or self._wall_scaled.size() != self.size():
                self._wall_scaled = self._wall.scaled(self.size(), Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                                                      Qt.TransformationMode.SmoothTransformation)
            sx = (self._wall_scaled.width() - w) // 2
            sy = (self._wall_scaled.height() - h) // 2
            p.drawPixmap(0, 0, self._wall_scaled, sx, sy, w, h)
            p.fillRect(self.rect(), color("window", r("wallpaper_dim")))
        bg = r("background")
        inten = r("background_intensity")
        if "aurora" in bg:
            blobs = (("accent", 0.20, 0.10, 0.11), ("glow", 0.75, 0.25, 0.07), ("gold", 0.45, 0.85, 0.05))
            for i, (tok, bx, by, a) in enumerate(blobs):
                cx = w * (bx + 0.12 * math.sin(t * 0.11 + i * 2.1))
                cy = h * (by + 0.10 * math.cos(t * 0.09 + i * 1.3))
                rad = max(w, h) * (0.45 + 0.08 * math.sin(t * 0.15 + i))
                g = QRadialGradient(QPointF(cx, cy), rad)
                g.setColorAt(0.0, color(tok, a * (0.4 + inten)))
                g.setColorAt(1.0, color(tok, 0.0))
                p.fillRect(self.rect(), QBrush(g))
        if self.particles:
            p.setPen(Qt.PenStyle.NoPen)
            for pt in self.particles:
                pt[1] -= pt[3] * 0.033 * r("speed")
                if pt[1] < -0.05:
                    pt[:] = self._new_particle()
                x = (pt[0] + 0.015 * math.sin(t * 0.8 + pt[4])) * w
                tw = 0.35 + 0.35 * (1 + math.sin(t * 2.0 + pt[4]))
                c = color("glow" if pt[5] > 0.3 else "gold", tw * (0.25 + 0.5 * inten))
                p.setBrush(c)
                p.drawEllipse(QPointF(x, pt[1] * h), pt[2], pt[2])
        if self.stars:
            cx, cy = w / 2, h / 2
            span = math.hypot(cx, cy)
            p.setPen(Qt.PenStyle.NoPen)
            for st in self.stars:
                st[1] += st[2] * 0.004 * r("speed") * (1 + st[1] * 3)
                if st[1] > 1.0:
                    st[:] = self._new_star()
                d = st[1] * span
                size = 0.6 + st[1] * 2.2
                p.setBrush(color("text", min(1.0, st[1] * 1.6) * (0.35 + 0.5 * inten)))
                p.drawEllipse(QPointF(cx + math.cos(st[0]) * d, cy + math.sin(st[0]) * d), size, size)
        p.end()


# =========================================================================== transitions


class SlideOut(QWidget):
    """Shows a snapshot of the old page sliding/fading away over the new one."""

    def __init__(self, target: QWidget, snapshot: QPixmap, direction: int):
        super().__init__()
        _overlay(self, target)
        self.pix = snapshot
        self.direction = direction  # +1 deeper (old goes left), -1 up (old goes right), 0 fade
        self.progress = 0.0
        self.setGeometry(target.rect())
        self.show()
        self.raise_()
        self.anim = QVariantAnimation(self)
        self.anim.setStartValue(0.0)
        self.anim.setEndValue(1.0)
        self.anim.setDuration(dur(260))
        self.anim.setEasingCurve(easing())
        self.anim.valueChanged.connect(self._step)
        self.anim.finished.connect(self.deleteLater)
        self.anim.start()

    def _step(self, v) -> None:
        self.progress = float(v)
        self.update()

    def paintEvent(self, _ev) -> None:  # noqa: N802
        p = QPainter(self)
        k = self.progress
        p.setOpacity(max(0.0, 1.0 - k * 1.15))
        dx = int(-self.direction * self.width() * 0.18 * k)
        p.drawPixmap(dx, 0, self.pix)
        # accent sweep line
        if self.direction and level() >= 2:
            p.setOpacity(1.0 - k)
            x = int(self.width() * (k if self.direction > 0 else 1 - k))
            g = QLinearGradient(x - 60, 0, x + 60, 0)
            g.setColorAt(0, color("glow", 0.0))
            g.setColorAt(0.5, color("glow", 0.35))
            g.setColorAt(1, color("glow", 0.0))
            p.fillRect(QRect(x - 60, 0, 120, self.height()), QBrush(g))
        p.end()


class Veil(QWidget):
    """A window-coloured cover that dissolves to reveal new content (tab switches)."""

    def __init__(self, target: QWidget):
        super().__init__()
        _overlay(self, target)
        self.k = 1.0
        self.setGeometry(target.rect())
        self.show()
        self.raise_()
        a = QVariantAnimation(self)
        a.setStartValue(1.0)
        a.setEndValue(0.0)
        a.setDuration(dur(220))
        a.setEasingCurve(easing())
        a.valueChanged.connect(lambda v: (setattr(self, "k", float(v)), self.update()))
        a.finished.connect(self.deleteLater)
        a.start()
        self.anim = a

    def paintEvent(self, _ev) -> None:  # noqa: N802
        p = QPainter(self)
        p.fillRect(self.rect(), color("window", 0.85 * self.k))
        p.end()


def page_transition(target: QWidget, snapshot: QPixmap | None, direction: int) -> None:
    if not enabled("page_transitions") or snapshot is None or snapshot.isNull():
        return
    SlideOut(target, snapshot, direction)


# =========================================================================== ripples & sparkles


class Ripple(QWidget):
    def __init__(self, viewport: QWidget, pos: QPoint):
        super().__init__()
        _overlay(self, viewport)
        self.center = QPointF(pos)
        self.k = 0.0
        self.setGeometry(viewport.rect())
        self.show()
        a = QVariantAnimation(self)
        a.setStartValue(0.0)
        a.setEndValue(1.0)
        a.setDuration(dur(420))
        a.setEasingCurve(QEasingCurve(QEasingCurve.Type.OutCubic))
        a.valueChanged.connect(lambda v: (setattr(self, "k", float(v)), self.update()))
        a.finished.connect(self.deleteLater)
        a.start()
        self.anim = a

    def paintEvent(self, _ev) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        rad = 6 + 70 * self.k
        p.setPen(QPen(color("glow", 0.7 * (1 - self.k)), 2.0))
        p.setBrush(color("accent", 0.18 * (1 - self.k)))
        p.drawEllipse(self.center, rad, rad)
        if level() == 3:
            p.setPen(QPen(color("gold", 0.6 * (1 - self.k)), 1.2))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawEllipse(self.center, rad * 0.6, rad * 0.6)
        p.end()


class Sparkles(QWidget):
    """Little stars that follow the cursor and fade (motion 'unhinged' toy)."""

    def __init__(self, host: QWidget):
        super().__init__(host)
        _overlay(self, host)
        self.host = host
        self.dots: list[list[float]] = []   # x, y, vx, vy, life, hue
        self.timer = QTimer(self)
        self.timer.setInterval(16)
        self.timer.timeout.connect(self._tick)
        self.setGeometry(host.rect())
        host.installEventFilter(self)

    def eventFilter(self, obj, ev) -> bool:  # noqa: N802
        if obj is self.host and ev.type() == QEvent.Type.Resize:
            self.setGeometry(self.host.rect())
        return False

    def emit_at(self, pos: QPoint) -> None:
        if not enabled("cursor_sparkles"):
            return
        for _ in range(2 if level() < 3 else 3):
            self.dots.append([pos.x(), pos.y(), random.uniform(-0.8, 0.8), random.uniform(-1.4, -0.2),
                              1.0, random.random()])
        del self.dots[:-140]
        self.raise_()
        if not self.timer.isActive():
            self.timer.start()

    def _tick(self) -> None:
        for d in self.dots:
            d[0] += d[2]
            d[1] += d[3]
            d[3] += 0.05
            d[4] -= 0.03
        self.dots = [d for d in self.dots if d[4] > 0]
        if not self.dots:
            self.timer.stop()
        self.update()

    def paintEvent(self, _ev) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        for x, y, _vx, _vy, life, hue in self.dots:
            p.setBrush(color("gold" if hue > 0.6 else "glow", life))
            s = 1.0 + 2.5 * life
            path = QPainterPath()
            path.moveTo(x, y - s * 1.6)
            path.lineTo(x + s * 0.5, y)
            path.lineTo(x, y + s * 1.6)
            path.lineTo(x - s * 0.5, y)
            path.closeSubpath()
            p.drawPath(path)
        p.end()


# =========================================================================== toasts


class Toast(QLabel):
    _stack: list["Toast"] = []

    def __init__(self, host: QWidget, text: str, seconds: float = 3.0):
        super().__init__(text, host)
        self.host = host
        self.setWordWrap(True)
        self.setMaximumWidth(380)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setStyleSheet(
            f"QLabel {{ background: {_STATE['tokens']['surface']}; color: {_STATE['tokens']['text']};"
            f" border: 1px solid {_STATE['tokens']['border_strong']}; border-radius: {_STATE['tokens']['radius_lg']};"
            f" padding: 9px 14px; }}")
        self.adjustSize()
        Toast._stack.append(self)
        end = self._slot_pos()
        start = end + QPoint(0, 24)
        self.move(start)
        self.show()
        self.raise_()
        self.anim = QPropertyAnimation(self, b"pos", self)
        self.anim.setDuration(dur(320))
        self.anim.setStartValue(start)
        self.anim.setEndValue(end)
        self.anim.setEasingCurve(easing("bounce"))
        self.anim.start()
        if level() >= 2:
            glow = QGraphicsDropShadowEffect(self)
            glow.setBlurRadius(28)
            glow.setOffset(0, 4)
            glow.setColor(color("accent", 0.45))
            self.setGraphicsEffect(glow)
        QTimer.singleShot(int(seconds * 1000), self._leave)

    def _slot_pos(self) -> QPoint:
        y = self.host.height() - 44
        for t in Toast._stack:
            if t is self:
                break
            y -= t.height() + 8
        return QPoint(self.host.width() - self.width() - 18, y - self.height())

    def _leave(self) -> None:
        a = QPropertyAnimation(self, b"pos", self)
        a.setDuration(dur(240))
        a.setStartValue(self.pos())
        a.setEndValue(QPoint(self.host.width() + 10, self.pos().y()))
        a.setEasingCurve(QEasingCurve(QEasingCurve.Type.InCubic))
        a.finished.connect(self._gone)
        a.start()
        self.anim = a

    def _gone(self) -> None:
        if self in Toast._stack:
            Toast._stack.remove(self)
        self.deleteLater()


def toast(host: QWidget, text: str, seconds: float = 3.0) -> None:
    if text and enabled("toasts"):
        Toast(host, text, seconds)


# =========================================================================== logo


def paint_logo(p: QPainter, rect: QRectF, angle: float, pulse: float = 0.0) -> None:
    """The Aether mark (folder + gem + orbit), drawn natively so no SVG module is needed."""
    s = min(rect.width(), rect.height()) / 512.0
    p.save()
    p.translate(rect.center().x() - 256 * s, rect.center().y() - 256 * s)
    p.scale(s, s)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    back = QPainterPath()
    back.addRoundedRect(QRectF(64, 120, 384, 300), 34, 34)
    tab = QPainterPath()
    tab.addRoundedRect(QRectF(64, 96, 150, 70), 26, 26)
    back = back.united(tab)
    g = QLinearGradient(0, 96, 0, 420)
    g.setColorAt(0, color("accent").darker(130))
    g.setColorAt(1, color("accent").darker(170))
    p.fillPath(back, QBrush(g))
    front = QPainterPath()
    front.addRoundedRect(QRectF(64, 170, 384, 250), 30, 30)
    g2 = QLinearGradient(0, 170, 0, 420)
    g2.setColorAt(0, color("glow"))
    g2.setColorAt(1, color("accent"))
    p.fillPath(front, QBrush(g2))
    # gem
    p.translate(256, 296)
    gem = QPainterPath()
    gem.moveTo(0, -86)
    gem.lineTo(58, -20)
    gem.lineTo(0, 74)
    gem.lineTo(-58, -20)
    gem.closeSubpath()
    gg = QLinearGradient(-58, -86, 58, 74)
    gg.setColorAt(0, color("gold").lighter(135))
    gg.setColorAt(1, color("gold"))
    p.fillPath(gem, QBrush(gg))
    hi = QPainterPath()
    hi.moveTo(0, -86)
    hi.lineTo(58, -20)
    hi.lineTo(0, -2)
    hi.closeSubpath()
    p.fillPath(hi, QColor(255, 255, 255, 120))
    if pulse > 0:
        p.setPen(QPen(color("gold", 0.5 * pulse), 10))
        p.drawPath(gem)
    # orbit
    p.rotate(-14 + angle)
    p.setPen(QPen(QColor(240, 252, 255, 170), 9, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawArc(QRectF(-124, -34, 248, 68), 30 * 16, 300 * 16)
    p.restore()


class AnimatedLogo(QWidget):
    """Toolbar logo: the orbit turns slowly, faster while something is busy."""

    def __init__(self, parent=None, size: int = 26):
        super().__init__(parent)
        self.setFixedSize(size + 8, size + 4)
        self.angle = 0.0
        self.busy = False
        self.pulse = 0.0
        self.timer = QTimer(self)
        self.timer.setInterval(33)
        self.timer.timeout.connect(self._tick)
        self.setToolTip("Aether")
        self.reconfigure()

    def reconfigure(self) -> None:
        if enabled("animated_logo"):
            self.timer.start()
        else:
            self.timer.stop()
            self.angle = 0.0
            self.update()

    def set_busy(self, busy: bool) -> None:
        self.busy = busy

    def _tick(self) -> None:
        self.angle = (self.angle + (9.0 if self.busy else 0.8) * r("speed")) % 360
        self.pulse = 0.5 + 0.5 * math.sin(time.monotonic() * 4) if self.busy else max(0.0, self.pulse - 0.05)
        self.update()

    def paintEvent(self, _ev) -> None:  # noqa: N802
        p = QPainter(self)
        paint_logo(p, QRectF(self.rect()), self.angle, self.pulse)
        p.end()


class Splash(QWidget):
    """Startup flourish: the logo pops in, the orbit spins once, then everything fades away."""

    def __init__(self, host: QWidget):
        super().__init__(host)
        _overlay(self, host)
        self.k = 0.0
        self.setGeometry(host.rect())
        self.show()
        self.raise_()
        a = QVariantAnimation(self)
        a.setStartValue(0.0)
        a.setEndValue(1.0)
        a.setDuration(max(500, dur(1100)))
        a.valueChanged.connect(lambda v: (setattr(self, "k", float(v)), self.update()))
        a.finished.connect(self.deleteLater)
        a.start()
        self.anim = a

    def paintEvent(self, _ev) -> None:  # noqa: N802
        k = self.k
        p = QPainter(self)
        fade = 1.0 if k < 0.6 else max(0.0, 1 - (k - 0.6) / 0.4)
        p.fillRect(self.rect(), color("window", 0.96 * fade))
        pop = QEasingCurve(QEasingCurve.Type.OutBack).valueForProgress(min(1.0, k / 0.45))
        size = 150 * (0.4 + 0.6 * pop) * (1 + 0.6 * max(0.0, k - 0.6))
        p.setOpacity(fade)
        rect = QRectF(self.width() / 2 - size / 2, self.height() / 2 - size / 2 - 20, size, size)
        # soft halo
        halo = QRadialGradient(rect.center(), size)
        halo.setColorAt(0, color("accent", 0.35))
        halo.setColorAt(1, color("accent", 0.0))
        p.fillRect(self.rect(), QBrush(halo))
        paint_logo(p, rect, 360 * QEasingCurve(QEasingCurve.Type.InOutCubic).valueForProgress(k), 1 - k)
        f = p.font()
        f.setPointSizeF(max(14.0, f.pointSizeF() * 1.9))
        f.setWeight(QFont.Weight.DemiBold)
        f.setLetterSpacing(QFont.SpacingType.PercentageSpacing, 100 + 40 * (1 - min(1.0, k / 0.6)))
        p.setFont(f)
        p.setPen(color("text", fade))
        p.drawText(QRectF(0, rect.bottom() + 12, self.width(), 40), Qt.AlignmentFlag.AlignHCenter, "Aether")
        p.end()


# =========================================================================== app-wide hover glow / menu fade


class GlowFilter(QObject):
    """Buttons glow softly in the accent colour while hovered."""

    def eventFilter(self, obj, ev) -> bool:  # noqa: N802
        et = ev.type()
        if et in (QEvent.Type.Enter, QEvent.Type.Leave) and isinstance(obj, QAbstractButton) \
                and enabled("hover_glow"):
            eff = obj.graphicsEffect()
            if eff is not None and not getattr(eff, "_aether_glow", False):
                return False
            if eff is None:
                eff = QGraphicsDropShadowEffect(obj)
                eff._aether_glow = True
                eff.setOffset(0, 0)
                eff.setBlurRadius(0)
                obj.setGraphicsEffect(eff)
            eff.setColor(color("glow", 0.75))
            a = QPropertyAnimation(eff, b"blurRadius", obj)
            a.setDuration(dur(180))
            a.setStartValue(eff.blurRadius())
            a.setEndValue(18.0 + 8 * (level() == 3) if et == QEvent.Type.Enter else 0.0)
            a.setEasingCurve(easing())
            obj._aether_glow_anim = a
            a.start()
        elif et == QEvent.Type.Show and isinstance(obj, QMenu) and enabled():
            # works on X11 and most compositors; silently ignored where unsupported
            obj.setWindowOpacity(0.0)
            a = QPropertyAnimation(obj, b"windowOpacity", obj)
            a.setDuration(dur(140))
            a.setStartValue(0.0)
            a.setEndValue(1.0)
            obj._aether_fade = a
            a.start()
        return False


# =========================================================================== wiring into the main window


class MotionController(QObject):
    """Attaches all effects to a MainWindow without the window needing to know about them."""

    def __init__(self, window, cfg):
        super().__init__(window)
        self.win = window
        self.cfg = cfg
        configure(cfg.get("rice") or {})
        root = window.centralWidget()
        self.ambient = Ambient(root)
        self.sparkles = Sparkles(root)
        self.glow = GlowFilter(self)
        QApplication.instance().installEventFilter(self.glow)
        self.logo = AnimatedLogo()
        tb = getattr(window, "toolbar", None)
        if tb is not None:
            first = tb.actions()[0] if tb.actions() else None
            if first is not None:
                tb.insertWidget(first, self.logo)
                tb.insertSeparator(first)
            else:
                tb.addWidget(self.logo)
        jobs = getattr(window, "jobs", None)
        if jobs is not None and hasattr(jobs, "changed"):
            jobs.changed.connect(lambda: self.logo.set_busy(bool(jobs.jobs)))
        # hook panes: existing and future ones
        self._hooked: set[int] = set()
        orig_make = window.make_pane

        def make_pane():
            pane = orig_make()
            self.hook_pane(pane)
            return pane
        window.make_pane = make_pane
        for p in window._all_panes():
            self.hook_pane(p)
        window.tabs.currentChanged.connect(self._tab_changed)
        # toasts mirror the status-bar messages
        orig_msg = window.show_message

        def show_message(text: str, seconds: float = 6.0):
            orig_msg(text, seconds)
            if text and not text.endswith("…"):
                toast(window.centralWidget(), text, min(seconds, 4.0))
        window.show_message = show_message
        app = QApplication.instance()
        app.applicationStateChanged.connect(self._app_state)
        if enabled("splash"):
            QTimer.singleShot(0, lambda: Splash(window.centralWidget()))

    # ---------------------------------------------------------------- panes
    def hook_pane(self, pane) -> None:
        if id(pane) in self._hooked:
            return
        self._hooked.add(id(pane))
        orig_nav = pane.navigate

        def navigate(location, *a, **k):
            old = pane.location
            snap = None
            if enabled("page_transitions") and old and pane.isVisible():
                try:
                    snap = pane.stack.grab()
                except RuntimeError:
                    snap = None
            ok = orig_nav(location, *a, **k)
            if ok and snap is not None and pane.location != old:
                new = pane.location
                direction = 1 if new.startswith(old.rstrip("/") + "/") else (-1 if old.startswith(new) else 0)
                page_transition(pane.stack, snap, direction)
            return ok
        pane.navigate = navigate
        for view in getattr(pane, "views", {}).values():
            vp = view.viewport()
            vp.installEventFilter(self)
            vp.setMouseTracking(True)

    def eventFilter(self, obj, ev) -> bool:  # noqa: N802
        et = ev.type()
        if et == QEvent.Type.MouseButtonPress and enabled("click_ripple"):
            Ripple(obj, ev.position().toPoint())
        elif et == QEvent.Type.MouseMove and enabled("cursor_sparkles"):
            root = self.win.centralWidget()
            self.sparkles.emit_at(obj.mapTo(root, ev.position().toPoint()))
        return False

    def _tab_changed(self, _i: int) -> None:
        if enabled("page_transitions") and self.win.tabs.currentWidget() is not None:
            Veil(self.win.tabs.currentWidget())

    def _app_state(self, state) -> None:
        if r("pause_when_inactive"):
            self.ambient.set_running(state == Qt.ApplicationState.ApplicationActive)

    # ---------------------------------------------------------------- live updates
    def reconfigure(self, rice: dict) -> None:
        configure(rice)
        self.ambient.reconfigure()
        self.logo.reconfigure()
        self.ambient.update()
