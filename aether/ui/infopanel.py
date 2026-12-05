"""Right-hand X-Ray preview & inspection panel: interactive image RGBA/EXIF peek, video player, code highlight."""

from __future__ import annotations

import html
import os
import stat
import struct
import time

from PyQt6.QtCore import QPointF, QRectF, QSize, Qt, QUrl, pyqtSignal
from PyQt6.QtGui import QColor, QImage, QImageReader, QPainter, QPixmap, QWheelEvent
from PyQt6.QtWidgets import (
    QFormLayout,
    QFrame,
    QGraphicsPixmapItem,
    QGraphicsScene,
    QGraphicsView,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSlider,
    QTextBrowser,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from aether import archives
from aether.ui.dialogs import mime_of
from aether.ui.icons import icon
from aether.ui.pane import human_size
from aether.ui.theme import HAVE_PYGMENTS, colors, pygments_style

try:
    from PyQt6.QtMultimedia import QAudioOutput, QMediaMetaData, QMediaPlayer
    from PyQt6.QtMultimediaWidgets import QVideoWidget
    HAVE_MULTIMEDIA = True
except ImportError:  # pragma: no cover
    HAVE_MULTIMEDIA = False

TEXT_LIMIT = 64 * 1024

_EXIF_TAGS = {
    0x010F: "Make",
    0x0110: "Model",
    0x0112: "Orientation",
    0x0131: "Software",
    0x0132: "Date/Time",
    0x829A: "Exposure",
    0x829D: "Aperture",
    0x8827: "ISO",
    0x9003: "Taken",
    0x920A: "Focal Length",
    0xA002: "EXIF Width",
    0xA003: "EXIF Height",
}


def extract_exif(path: str) -> dict[str, str]:
    """Pure-Python EXIF/TIFF tag extractor for JPEG and TIFF images (no external binaries required)."""
    out: dict[str, str] = {}
    try:
        with open(path, "rb") as fh:
            head = fh.read(128 * 1024)
    except OSError:
        return out

    tiff_bytes = b""
    if head.startswith(b"\xff\xd8"):
        pos = 2
        while pos + 4 <= len(head):
            if head[pos] != 0xFF:
                break
            marker = head[pos + 1]
            if marker in (0xD9, 0xDA):
                break
            if pos + 4 > len(head):
                break
            seg_len = struct.unpack(">H", head[pos + 2:pos + 4])[0]
            seg = head[pos + 4:pos + 2 + seg_len]
            if marker == 0xE1 and seg.startswith(b"Exif\x00\x00"):
                tiff_bytes = seg[6:]
                break
            pos += 2 + seg_len
    elif head[:4] in (b"II*\x00", b"MM\x00*"):
        tiff_bytes = head

    if len(tiff_bytes) < 8:
        return out
    endian = "<" if tiff_bytes[:2] == b"II" else ">"
    if tiff_bytes[:2] not in (b"II", b"MM"):
        return out

    def _read_ifd(offset: int, depth: int = 0) -> None:
        if depth > 2 or offset <= 0 or offset + 2 > len(tiff_bytes):
            return
        count = struct.unpack_from(endian + "H", tiff_bytes, offset)[0]
        for i in range(min(count, 128)):
            entry_off = offset + 2 + i * 12
            if entry_off + 12 > len(tiff_bytes):
                break
            tag, typ, cnt, val_raw = struct.unpack_from(endian + "HHII", tiff_bytes, entry_off)
            if tag == 0x8769:  # ExifIFD pointer
                _read_ifd(val_raw, depth + 1)
                continue
            label = _EXIF_TAGS.get(tag)
            if not label:
                continue
            val_str = _decode_exif_val(tiff_bytes, endian, typ, cnt, val_raw, entry_off + 8, tag)
            if val_str:
                out[label] = val_str

    first_ifd = struct.unpack_from(endian + "I", tiff_bytes, 4)[0]
    _read_ifd(first_ifd)
    return out


def _decode_exif_val(buf: bytes, endian: str, typ: int, cnt: int, val_raw: int,
                     inline_off: int, tag: int) -> str:
    type_sizes = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 7: 1, 9: 4, 10: 8}
    sz = type_sizes.get(typ, 0) * cnt
    if sz <= 0:
        return ""
    raw = buf[inline_off:inline_off + sz] if sz <= 4 else buf[val_raw:val_raw + sz]
    if len(raw) < sz:
        return ""
    if typ == 2:
        return raw.split(b"\x00", 1)[0].decode("utf-8", "replace").strip()
    if typ == 3 and cnt >= 1:
        v = struct.unpack_from(endian + "H", raw, 0)[0]
        return str(v)
    if typ == 4 and cnt >= 1:
        v = struct.unpack_from(endian + "I", raw, 0)[0]
        return str(v)
    if typ in (5, 10) and cnt >= 1:
        fmt = endian + ("II" if typ == 5 else "ii")
        num, den = struct.unpack_from(fmt, raw, 0)
        if den == 0:
            return ""
        if tag == 0x829A:  # Exposure time
            return f"1/{round(den / num)}s" if num > 0 and num < den else f"{num / den:.2f}s"
        if tag == 0x829D:  # FNumber
            return f"f/{num / den:.1f}"
        if tag == 0x920A:  # Focal length
            return f"{num / den:.1f} mm"
        return f"{num / den:.2f}"
    return ""


# =========================================================================== X-Ray image peek


class ImagePeekWidget(QWidget):
    """Pan/zoom image viewer with live RGBA pixel inspector."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._image = QImage()
        self._zoom = 1.0
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)

        self.scene = QGraphicsScene(self)
        self.pixmap_item = QGraphicsPixmapItem()
        self.scene.addItem(self.pixmap_item)

        self.view = _ZoomPanView(self.scene, self)
        self.view.setMinimumHeight(200)
        self.view.hovered_pixel.connect(self._on_pixel_hover)
        self.view.zoomed.connect(self._on_zoom_changed)
        lay.addWidget(self.view, 1)

        bar = QHBoxLayout()
        bar.setSpacing(6)
        self.swatch = QLabel()
        self.swatch.setFixedSize(16, 16)
        self.swatch.setStyleSheet("border: 1px solid rgba(0, 188, 212, 0.4); border-radius: 3px; background: #000;")
        bar.addWidget(self.swatch)
        self.rgba_label = QLabel("Hover image to inspect RGBA")
        self.rgba_label.setObjectName("Hint")
        bar.addWidget(self.rgba_label, 1)
        fit_btn = QToolButton()
        fit_btn.setText("Fit")
        fit_btn.clicked.connect(self.fit)
        bar.addWidget(fit_btn)
        one_btn = QToolButton()
        one_btn.setText("1:1")
        one_btn.clicked.connect(self.reset_1_1)
        bar.addWidget(one_btn)
        lay.addLayout(bar)

    def set_image(self, img: QImage) -> None:
        self._image = img
        self.pixmap_item.setPixmap(QPixmap.fromImage(img))
        self.scene.setSceneRect(QRectF(img.rect()))
        self.rgba_label.setText(f"{img.width()}×{img.height()} · Hover for RGBA")
        self.fit()

    def clear(self) -> None:
        self._image = QImage()
        self.pixmap_item.setPixmap(QPixmap())
        self.rgba_label.setText("")

    def fit(self) -> None:
        if self._image.isNull():
            return
        self.view.resetTransform()
        self.view.fitInView(self.pixmap_item, Qt.AspectRatioMode.KeepAspectRatio)
        self._zoom = self.view.transform().m11()

    def reset_1_1(self) -> None:
        self.view.resetTransform()
        self._zoom = 1.0

    def _on_zoom_changed(self, factor: float) -> None:
        self._zoom = factor

    def _on_pixel_hover(self, pt: QPointF) -> None:
        if self._image.isNull():
            return
        x, y = int(pt.x()), int(pt.y())
        if 0 <= x < self._image.width() and 0 <= y < self._image.height():
            c = self._image.pixelColor(x, y)
            self.swatch.setStyleSheet(
                f"border: 1px solid rgba(255,255,255,0.35); border-radius: 3px; "
                f"background: rgba({c.red()},{c.green()},{c.blue()},{c.alpha()});"
            )
            self.rgba_label.setText(
                f"({x},{y}) rgba({c.red()},{c.green()},{c.blue()},{c.alpha()}) #{c.red():02x}{c.green():02x}{c.blue():02x}"
            )


class _ZoomPanView(QGraphicsView):
    hovered_pixel = pyqtSignal(QPointF)
    zoomed = pyqtSignal(float)

    def __init__(self, scene: QGraphicsScene, parent=None):
        super().__init__(scene, parent)
        self.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform)
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setMouseTracking(True)
        self.setFrameShape(QFrame.Shape.NoFrame)

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802
        factor = 1.15 if event.angleDelta().y() > 0 else 1 / 1.15
        self.scale(factor, factor)
        self.zoomed.emit(self.transform().m11())
        event.accept()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        self.hovered_pixel.emit(self.mapToScene(event.position().toPoint()))
        super().mouseMoveEvent(event)


# =========================================================================== X-Ray video peek


class VideoPeekWidget(QWidget):
    """Lightweight embedded QMediaPlayer / QVideoWidget preview with scrubbing, volume & loop."""

    metadata_ready = pyqtSignal(dict)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._scrubbing = False
        self._duration_ms = 0
        self._loop = False

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)

        if HAVE_MULTIMEDIA:
            self.video = QVideoWidget()
            self.video.setMinimumHeight(200)
            self.audio = QAudioOutput(self)
            self.audio.setVolume(0.7)
            self.player = QMediaPlayer(self)
            self.player.setAudioOutput(self.audio)
            self.player.setVideoOutput(self.video)
            self.player.durationChanged.connect(self._on_duration)
            self.player.positionChanged.connect(self._on_position)
            self.player.playbackStateChanged.connect(self._on_state)
            self.player.metaDataChanged.connect(self._on_metadata)
            lay.addWidget(self.video, 1)
        else:
            self.player = None
            lbl = QLabel("QtMultimedia unavailable for inline video playback")
            lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            lay.addWidget(lbl, 1)

        scrub_row = QHBoxLayout()
        self.btn_play = QPushButton("▶")
        self.btn_play.setFixedWidth(34)
        self.btn_play.clicked.connect(self.toggle_play)
        scrub_row.addWidget(self.btn_play)

        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(0, 0)
        self.slider.sliderPressed.connect(lambda: setattr(self, "_scrubbing", True))
        self.slider.sliderReleased.connect(self._finish_scrub)
        self.slider.sliderMoved.connect(self._seek)
        scrub_row.addWidget(self.slider, 1)

        self.time_lbl = QLabel("00:00 / 00:00")
        self.time_lbl.setObjectName("Hint")
        scrub_row.addWidget(self.time_lbl)
        lay.addLayout(scrub_row)

        ctrl_row = QHBoxLayout()
        ctrl_row.addWidget(QLabel("Vol:"))
        self.vol = QSlider(Qt.Orientation.Horizontal)
        self.vol.setRange(0, 100)
        self.vol.setValue(70)
        self.vol.setMaximumWidth(90)
        self.vol.valueChanged.connect(self._set_volume)
        ctrl_row.addWidget(self.vol)
        ctrl_row.addStretch(1)
        self.btn_loop = QPushButton("Loop")
        self.btn_loop.setCheckable(True)
        self.btn_loop.toggled.connect(self._set_loop)
        ctrl_row.addWidget(self.btn_loop)
        lay.addLayout(ctrl_row)

    @staticmethod
    def _fmt_ms(ms: int) -> str:
        s = max(0, ms // 1000)
        m, s = divmod(s, 60)
        h, m = divmod(m, 60)
        return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"

    def load(self, path: str, autoplay: bool = False) -> None:
        self.stop()
        if not HAVE_MULTIMEDIA or self.player is None:
            return
        self.player.setSource(QUrl.fromLocalFile(path))
        if autoplay:
            self.player.play()

    def stop(self) -> None:
        if HAVE_MULTIMEDIA and self.player is not None:
            self.player.stop()
            self.player.setSource(QUrl())
        self.slider.setValue(0)
        self.time_lbl.setText("00:00 / 00:00")
        self.btn_play.setText("▶")

    def toggle_play(self) -> None:
        if not HAVE_MULTIMEDIA or self.player is None:
            return
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.player.pause()
        else:
            self.player.play()

    def _set_volume(self, val: int) -> None:
        if HAVE_MULTIMEDIA and self.player is not None:
            self.audio.setVolume(val / 100.0)

    def _set_loop(self, on: bool) -> None:
        self._loop = on
        if HAVE_MULTIMEDIA and self.player is not None:
            self.player.setLoops(QMediaPlayer.Loops.Infinite if on else 1)

    def _on_duration(self, ms: int) -> None:
        self._duration_ms = ms
        self.slider.setRange(0, max(0, ms))
        self._update_time_label(self.player.position() if self.player else 0)

    def _on_position(self, ms: int) -> None:
        if not self._scrubbing:
            self.slider.setValue(ms)
        self._update_time_label(ms)

    def _update_time_label(self, pos: int) -> None:
        self.time_lbl.setText(f"{self._fmt_ms(pos)} / {self._fmt_ms(self._duration_ms)}")

    def _seek(self, ms: int) -> None:
        if HAVE_MULTIMEDIA and self.player is not None:
            self.player.setPosition(ms)
        self._update_time_label(ms)

    def _finish_scrub(self) -> None:
        self._scrubbing = False
        self._seek(self.slider.value())

    def _on_state(self, state) -> None:
        if HAVE_MULTIMEDIA:
            playing = state == QMediaPlayer.PlaybackState.PlayingState
            self.btn_play.setText("⏸" if playing else "▶")

    def _on_metadata(self) -> None:
        if not HAVE_MULTIMEDIA or self.player is None:
            return
        md = self.player.metaData()
        info: dict[str, str] = {}
        if self._duration_ms:
            info["Duration"] = self._fmt_ms(self._duration_ms)
        res = md.value(QMediaMetaData.Key.Resolution)
        if res is not None and res.isValid():
            info["Resolution"] = f"{res.width()} × {res.height()}"
        codec = md.stringValue(QMediaMetaData.Key.VideoCodec)
        if codec:
            info["Codec"] = codec
        if info:
            self.metadata_ready.emit(info)


# =========================================================================== InfoPanel


class InfoPanel(QFrame):
    def __init__(self, cfg, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self.setObjectName("InfoPanel")
        self.setMinimumWidth(260)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        outer.addWidget(scroll)
        body = QWidget()
        scroll.setWidget(body)
        self.lay = QVBoxLayout(body)
        self.lay.setContentsMargins(14, 14, 14, 14)

        self.preview = QLabel()
        self.preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview.setMinimumHeight(140)
        self.lay.addWidget(self.preview)

        self.image_peek = ImagePeekWidget()
        self.image_peek.hide()
        self.lay.addWidget(self.image_peek)

        self.video_peek = VideoPeekWidget()
        self.video_peek.metadata_ready.connect(self._append_video_meta)
        self.video_peek.hide()
        self.lay.addWidget(self.video_peek)

        self.text = QTextBrowser()
        self.text.setMinimumHeight(220)
        self.text.hide()
        self.lay.addWidget(self.text)

        self.title = QLabel()
        self.title.setObjectName("InfoTitle")
        self.title.setWordWrap(True)
        self.title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.title.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.lay.addWidget(self.title)

        self.form = QFormLayout()
        self.form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        self.lay.addLayout(self.form)
        self.lay.addStretch(1)
        self.path = ""
        self._video_meta_rows: set[str] = set()

    def _row(self, key: str, value: str) -> None:
        k = QLabel(key)
        k.setObjectName("InfoKey")
        v = QLabel(value)
        v.setWordWrap(True)
        v.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.form.addRow(k, v)

    def _clear_form(self) -> None:
        while self.form.rowCount():
            self.form.removeRow(0)
        self._video_meta_rows.clear()

    def _hide_peeks(self) -> None:
        self.text.hide()
        self.image_peek.hide()
        self.video_peek.stop()
        self.video_peek.hide()
        self.preview.show()

    def _append_video_meta(self, info: dict[str, str]) -> None:
        for k, v in info.items():
            label = f"{k}:"
            if label not in self._video_meta_rows:
                self._video_meta_rows.add(label)
                self._row(label, v)

    def show_paths(self, paths: list[str], folder: str = "", autoplay_video: bool = False) -> None:
        self._clear_form()
        self._hide_peeks()
        if not paths:
            p = folder
            if not p or p.endswith(":"):
                self.title.setText("")
                self.preview.clear()
                return
            paths = [p]
        if len(paths) > 1:
            self.path = ""
            self.preview.setPixmap(icon("edit-copy").pixmap(96, 96))
            self.title.setText(f"{len(paths)} items selected")
            total = 0
            for p in paths:
                try:
                    if not os.path.isdir(p):
                        total += os.lstat(p).st_size
                except OSError:
                    pass
            self._row("Files size:", human_size(total))
            return

        path = paths[0]
        self.path = path

        # Handle virtual archive paths seamlessly for X-Ray peeks
        parsed = archives.parse_archive_uri(path)
        if parsed is not None:
            arc, inner = parsed
            self.title.setText(os.path.basename(inner or arc))
            if not inner:
                self.preview.setPixmap(icon("application-x-archive").pixmap(112, 112))
                self._row("Type:", "Archive")
                self._row("Location:", arc)
                return
            try:
                tmp = archives.extract_member_temp(arc, inner)
                if tmp and os.path.isfile(tmp):
                    self._show_local_file(tmp, display_path=f"{arc}#{inner}", autoplay_video=autoplay_video)
                    return
                if tmp and os.path.isdir(tmp):
                    self.preview.setPixmap(icon("folder").pixmap(112, 112))
                    self._row("Type:", "Archive Folder")
                    self._row("Archive:", arc)
                    return
            except Exception as exc:  # noqa: BLE001
                self.preview.setPixmap(icon("text-x-generic").pixmap(96, 96))
                self._row("Archive entry:", inner)
                self._row("Preview:", str(exc))
                return

        self._show_local_file(path, display_path=path, autoplay_video=autoplay_video)

    def _show_local_file(self, path: str, display_path: str, autoplay_video: bool = False) -> None:
        self.title.setText(os.path.basename(display_path.rstrip(os.sep)) or display_path)
        try:
            st = os.lstat(path)
        except OSError as exc:
            self.preview.clear()
            self._row("Error:", str(exc))
            return
        isdir = stat.S_ISDIR(st.st_mode) or os.path.isdir(path)
        m = mime_of(path)
        self._preview(path, m, isdir, autoplay_video=autoplay_video)
        self._row("Type:", "Folder" if isdir else m.comment())
        if not isdir:
            self._row("Size:", f"{human_size(st.st_size)}")
        else:
            try:
                n = len(os.listdir(path))
                self._row("Contains:", f"{n} item{'s' if n != 1 else ''}")
            except OSError:
                pass
        self._row("Modified:", time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime)))
        self._row("Permissions:", stat.filemode(st.st_mode))
        if os.path.islink(path):
            try:
                self._row("Link to:", os.readlink(path))
            except OSError:
                pass
        if not isdir and m.name().startswith("image/"):
            r = QImageReader(path)
            s = r.size()
            if s.isValid():
                self._row("Dimensions:", f"{s.width()} × {s.height()}")
            for k in r.textKeys()[:6]:
                val = r.text(k).strip()
                if val and len(val) < 120:
                    self._row(f"{k}:", val)
            for ek, ev in extract_exif(path).items():
                self._row(f"{ek}:", ev)
        self._row("Location:", os.path.dirname(display_path))

    def _preview(self, path: str, m, isdir: bool, autoplay_video: bool = False) -> None:
        if not isdir and m.name().startswith("image/"):
            try:
                if os.path.getsize(path) <= self.cfg.thumbnail_max_mb * 1024 * 1024 * 4:
                    r = QImageReader(path)
                    r.setAutoTransform(True)
                    size = r.size()
                    if size.isValid() and (size.width() > 2048 or size.height() > 2048):
                        r.setScaledSize(size.scaled(QSize(2048, 2048), Qt.AspectRatioMode.KeepAspectRatio))
                    img = r.read()
                    if not img.isNull():
                        self.preview.hide()
                        self.image_peek.set_image(img)
                        self.image_peek.show()
                        return
            except OSError:
                pass
        if not isdir and m.name().startswith("video/"):
            self.preview.hide()
            self.video_peek.show()
            self.video_peek.load(path, autoplay=autoplay_video)
            return
        if not isdir and (m.inherits("text/plain") or m.name() in ("application/json", "application/x-shellscript",
                                                                  "application/xml", "application/toml")):
            try:
                with open(path, "rb") as fh:
                    raw = fh.read(TEXT_LIMIT)
                if b"\0" not in raw[:4096]:
                    self._show_text(path, raw.decode("utf-8", "replace"))
                    return
            except OSError:
                pass
        ic = icon("folder") if isdir else icon(m.iconName())
        if ic.isNull():
            ic = icon(m.genericIconName()) if not isdir else ic
        self.preview.setPixmap(ic.pixmap(128, 128))

    def _show_text(self, path: str, text: str) -> None:
        self.preview.hide()
        self.text.show()
        lines = text.splitlines()[:300]
        body = "\n".join(lines)
        if HAVE_PYGMENTS:
            try:
                from pygments import highlight
                from pygments.formatters import HtmlFormatter
                from pygments.lexers import TextLexer, guess_lexer_for_filename
                try:
                    lexer = guess_lexer_for_filename(path, body)
                except Exception:  # noqa: BLE001
                    lexer = TextLexer()
                fmt = HtmlFormatter(style=pygments_style(self.cfg.theme), noclasses=True, nowrap=False)
                self.text.setHtml(highlight(body, lexer, fmt))
                return
            except Exception:  # noqa: BLE001
                pass
        c = colors(self.cfg.theme)
        self.text.setHtml(f"<pre style='color:{c['text']}'>{html.escape(body)}</pre>")
