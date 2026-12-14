"""Local markup editor. Edits live only in this window until the user saves a copy."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import (
    Qt, QRectF, QStandardPaths, QThread, QTimer, Signal, QEventLoop,
)
from PySide6.QtGui import (
    QColor, QIcon, QImage, QKeySequence, QPainter, QPainterPath, QPen, QPixmap, QShortcut, QTransform,
)
from PySide6.QtWidgets import (
    QButtonGroup, QCheckBox, QDialog, QFileDialog, QFrame, QGraphicsScene,
    QProgressDialog, QGraphicsView, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton, QScrollArea,
    QSizePolicy, QSlider, QSpinBox, QStackedWidget, QVBoxLayout, QWidget,
)

from .widgets import glyph, Choice
from .detail import DetailLayer
from qingscan.scanner_ui import _ScanWorker
from .signature import FORMATS, load_signature, signature_frame
from .mark_render import Mark, MarkError, Source, compose, export_copy, note_rect

TOOLS = {"redact": "永久遮盖", "watermark": "水印", "sign": "手写签名", "note": "文字批注"}
COLORS = {"墨蓝": "#164491", "黑色": "#121921", "朱红": "#bd3039"}
LEFT = Qt.MouseButton.LeftButton
CENTER = Qt.AlignmentFlag.AlignCenter


def _label(text, name="muted"):
    widget = QLabel(text, objectName=name)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setWordWrap(True)
    return widget


def _button(text, slot, name=""):
    widget = QPushButton(text, objectName=name)
    widget.setAutoDefault(False)
    widget.setCursor(Qt.CursorShape.PointingHandCursor)
    widget.clicked.connect(slot)
    return widget


def _row(parent=None, pad=0):
    box = QHBoxLayout(parent)
    box.setContentsMargins(pad, pad, pad, pad)
    box.setSpacing(8)
    return box


def _color():
    widget = Choice()
    for name, value in COLORS.items():
        swatch = QPixmap(14, 14)
        swatch.fill(QColor(value))
        widget.addItem(QIcon(swatch), name, value)
    return widget


def _slider(layout, name, low, high, default):
    line = _row()
    slider = QSlider(Qt.Orientation.Horizontal)
    slider.setRange(low, high)
    slider.setValue(default)
    slider.setAccessibleName(name)
    val = _label(str(default))
    val.setFixedWidth(28)
    slider.valueChanged.connect(lambda n: val.setText(str(n)))
    line.addWidget(_label(name, ""))
    line.addWidget(slider, 1)
    line.addWidget(val)
    layout.addLayout(line)
    return slider


def _constrain(rect, bounds):
    rect = QRectF(rect)
    rect.moveLeft(max(0, min(bounds.right() - rect.width(), rect.x())))
    rect.moveTop(max(0, min(bounds.bottom() - rect.height(), rect.y())))
    return rect


class SignaturePad(QWidget):
    changed = Signal()

    def __init__(self):
        super().__init__()
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.setFixedHeight(100)
        self.setAccessibleName("在此区域按住鼠标书写签名")
        self.strokes = []
        self.original = self.imported = None
        self.color = COLORS["墨蓝"]

    def mousePressEvent(self, event):
        if self.imported is None and event.button() == LEFT:
            self.strokes.append([event.position()])
            self.changed.emit()
            self.update()

    def mouseMoveEvent(self, event):
        if self.imported is None and event.buttons() & LEFT and self.strokes:
            self.strokes[-1].append(event.position())
            self.update()

    def set_picture(self, pixels=None, frame=None):
        self.original, self.imported = pixels, frame
        self.setCursor(Qt.CursorShape.ArrowCursor if frame is not None else Qt.CursorShape.CrossCursor)
        self.setAccessibleName("签名图片预览" if frame is not None else "在此区域按住鼠标书写签名")
        self.update()
        self.changed.emit()

    def clear(self):
        self.strokes.clear()
        self.set_picture()

    def _draw(self, p):
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(QPen(QColor(self.color), 2.6, Qt.PenStyle.SolidLine,
                      Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        for stroke in self.strokes:
            path = QPainterPath(stroke[0])
            for point in stroke[1:]:
                path.lineTo(point)
            if len(stroke) == 1:
                p.drawPoint(stroke[0])
            else:
                p.drawPath(path)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(QPen(QColor("#bfd0e5")))
        p.setBrush(QColor("#f9fbff"))
        p.drawRoundedRect(self.rect().adjusted(1, 1, -1, -1), 8, 8)
        if self.imported is not None:
            # A muted checkerboard distinguishes transparent areas from white paper.
            inside = self.rect().adjusted(4, 4, -4, -4)
            p.setClipRect(inside)
            for y in range(0, self.height(), 10):
                for x in range(y % 20, self.width(), 20):
                    p.fillRect(x, y, 10, 10, QColor("#e6ecf4"))
            target = self.imported.size().scaled(inside.size(), Qt.AspectRatioMode.KeepAspectRatio)
            scaled = self.imported.scaled(target, Qt.AspectRatioMode.KeepAspectRatio,
                                          Qt.TransformationMode.SmoothTransformation)
            p.drawImage(inside.center() - scaled.rect().center(), scaled)
        elif not self.strokes:
            p.setPen(QColor("#566c87"))
            p.drawText(self.rect(), CENTER, "在这里写下签名")
        else:
            self._draw(p)
        p.end()

    def image(self):
        if self.imported is not None:
            return self.imported
        if not self.strokes:
            return None
        points = [pt for stroke in self.strokes for pt in stroke]
        xs, ys = [p.x() for p in points], [p.y() for p in points]
        area = QRectF(min(xs) - 3, min(ys) - 3, max(xs) - min(xs) + 6, max(ys) - min(ys) + 6)
        area = area.intersected(QRectF(self.rect()))
        result = QImage(round(area.width() * 3), round(area.height() * 3),
                        QImage.Format.Format_ARGB32_Premultiplied)
        result.fill(Qt.GlobalColor.transparent)
        p = QPainter(result)
        p.scale(3, 3)
        p.translate(-area.topLeft())
        self._draw(p)
        p.end()
        return result


class MarkView(QGraphicsView):
    """Scene units are exact output pixels even when the view is zoomed."""
    def __init__(self, editor):
        super().__init__()
        self.editor = editor
        self.setScene(QGraphicsScene(self))
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setBackgroundBrush(QColor("#e5ecf6"))
        self.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setMouseTracking(True)
        self.setAccessibleName("标注画布")
        self.fit = True
        self.start = self.moving = self.ghost = self.panning = None
        self.bounds = QRectF()
        self.details = DetailLayer(self)

    def clear(self):
        self.details.detach()
        self.start = self.moving = self.ghost = self.panning = None
        self.scene().clear()
        self.scene().setSceneRect(QRectF())
        self.bounds = QRectF()
        if hasattr(self, "frame"):
            del self.frame, self.image_item
        self.resetTransform()
        self.fit = True
        self.viewport().unsetCursor()
        self.viewport().update()

    def display(self, frame, reset=False):
        self.details.detach()
        self.start = self.moving = self.ghost = self.panning = None
        self.scene().clear()
        src = self.editor.source
        w, h = src.full_size or (frame.width(), frame.height())
        self.bounds = QRectF(0, 0, w, h)
        self.frame = frame
        self.image_item = self.scene().addPixmap(QPixmap())
        self.image_item.setTransformationMode(Qt.TransformationMode.SmoothTransformation)
        pad = max(w, h) * .028
        self.scene().setSceneRect(self.bounds.adjusted(-pad, -pad, pad, pad))
        if src.full_size and w > frame.width():
            marks, index = self.editor.marks, self.editor.index
            self.details.attach((w, h), frame.width(), lambda box: src.region(box, marks, index))
        if reset:
            self.fit_page()
        else:
            self._resample()
        self.viewport().update()

    def _resample(self):
        if not hasattr(self, "frame"):
            return
        zoom = min(1.0, self.transform().m11() * self.devicePixelRatioF())
        w, h = self.bounds.width(), self.bounds.height()
        sw = min(self.frame.width(), max(1, round(w * zoom)))
        sh = min(self.frame.height(), max(1, round(h * zoom)))
        if self.image_item.pixmap().width() == sw and self.image_item.pixmap().height() == sh:
            return
        scaled = self.frame.scaled(sw, sh, Qt.AspectRatioMode.IgnoreAspectRatio,
                                   Qt.TransformationMode.SmoothTransformation)
        self.image_item.setPixmap(QPixmap.fromImage(scaled))
        self.image_item.setTransform(QTransform.fromScale(w / sw, h / sh))

    def fit_page(self):
        self.fit = True
        self.fitInView(self.sceneRect(), Qt.AspectRatioMode.KeepAspectRatio)
        self._resample()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.fit:
            QTimer.singleShot(0, self, lambda: self.fit_page() if self.fit else None)

    def zoom(self, factor):
        now = self.transform().m11()
        target = max(0.01, min(10, now * factor))
        self.fit = False
        self.scale(target / now, target / now)
        self._resample()

    def native_zoom(self):
        center = self.mapToScene(self.viewport().rect().center())
        self.fit = False
        scale = 1 / self.devicePixelRatioF()
        self.setTransform(QTransform.fromScale(scale, scale))
        self.centerOn(center)
        self._resample()

    def wheelEvent(self, event):
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self.zoom(1.25 if event.angleDelta().y() > 0 else 0.8)
            event.accept()
        else:
            super().wheelEvent(event)

    def _hit(self, pos):
        return next((mark for mark in reversed(self.editor.marks)
                     if mark.page == self.editor.index and mark.kind != "watermark"
                     and mark.rect.contains(pos)), None)

    def mousePressEvent(self, event):
        e = self.editor
        pos = self.mapToScene(event.position().toPoint())
        if event.button() == Qt.MouseButton.MiddleButton or (
                event.button() == LEFT and event.modifiers() & Qt.KeyboardModifier.AltModifier):
            self.panning = event.position()
            self.viewport().setCursor(Qt.CursorShape.ClosedHandCursor)
            return
        if event.button() != LEFT or not self.bounds.contains(pos) or not e.source:
            return
        self.setFocus()
        self.moving = self._hit(pos)
        if self.moving and (self.moving.kind != e.tool
                            or event.modifiers() & Qt.KeyboardModifier.ShiftModifier):
            self.moving = None
        e.select(self.moving)
        if self.moving or e.tool == "redact":
            self.start = pos
        elif e.tool in ("note", "sign"):
            e.place(pos)

    def mouseMoveEvent(self, event):
        if self.panning is not None:
            delta = event.position() - self.panning
            self.panning = event.position()
            for bar, value in [(self.horizontalScrollBar(), delta.x()), (self.verticalScrollBar(), delta.y())]:
                bar.setValue(bar.value() - round(value))
            return
        pos = self.mapToScene(event.position().toPoint())
        if self.start is not None:
            if self.moving:
                self.ghost = _constrain(self.moving.rect.translated(pos - self.start), self.bounds)
            else:
                self.ghost = QRectF(self.start, pos).normalized().intersected(self.bounds)
            self.viewport().update()
            return
        hit = self._hit(pos)
        cursor = Qt.CursorShape.CrossCursor
        if not self.bounds.contains(pos) or self.editor.tool == "watermark":
            cursor = Qt.CursorShape.ArrowCursor
        elif hit and hit.kind == self.editor.tool:
            cursor = Qt.CursorShape.SizeAllCursor
        self.viewport().setCursor(cursor)

    def mouseReleaseEvent(self, event):
        if self.panning is not None:
            self.panning = None
            self.viewport().unsetCursor()
            return
        if event.button() != LEFT or self.start is None:
            return
        self.mouseMoveEvent(event)
        rect, moving = self.ghost, self.moving
        self.start = self.moving = self.ghost = None
        e = self.editor
        if moving and rect != moving.rect:
            new = replace(moving, rect=rect)
            e.commit(tuple(new if m is moving else m for m in e.marks), new)
        elif not moving and min(rect.width(), rect.height()) >= 1:
            e.add(Mark("redact", e.index, QRectF(rect.toAlignedRect())))
        self.viewport().update()

    def drawForeground(self, painter, rect):
        selected = self.editor.selected
        box = self.ghost if self.ghost is not None else selected.rect if selected else None
        if not box:
            return
        if self.ghost and self.editor.tool == "redact":
            painter.fillRect(box, QColor("#000000"))
        pen = QPen(QColor("#377afa"), 2, Qt.PenStyle.DashLine)
        pen.setCosmetic(True)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRect(box)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace):
            self.editor.remove_selected()
            return
        super().keyPressEvent(event)


class ExportWorker(QThread):
    step = Signal(int)

    def __init__(self, source, marks, path, owner):
        super().__init__(owner)
        self.args = source, marks, path
        self.error = None

    def run(self):
        try:
            export_copy(*self.args, progress=self.step.emit)
        except Exception as exc:
            self.error = exc


class MarkupDialog(QDialog):
    scan_exported = Signal(bool)

    def __init__(self, parent=None, path=None, image=None, tool="redact", pdf_width_mm=None):
        super().__init__(parent)
        self.setWindowTitle("标注与遮盖  ·  轻扫")
        self.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint)
        self.setMinimumSize(890, 540)
        screen = self.screen().availableGeometry()
        self.resize(min(1140, screen.width() - 44), min(770, screen.height() - 78))
        self.setAcceptDrops(True)
        self.source = self.base = self.worker = self.selected = None
        self.index = 0
        self.marks = self.saved = ()
        self.history, self.future = [], []
        self.tool = tool if tool in TOOLS else "redact"
        self._build()
        self.choose_tool(self.tool)
        if path is not None or image is not None:
            self.load(path, image, pdf_width_mm=pdf_width_mm)

    def _build(self):
        self.setStyleSheet("""
            QPushButton#marktab { padding: 7px 13px; background: white; border: 1px solid transparent; }
            QPushButton#marktab:hover { background: #f0f5ff; }
            QPushButton#marktab:checked { color: #164ec1; font-weight: 600;
                background: #e9f1ff; border: 1px solid #abc5ff; }
            QLabel#risk { color: #834014; background: #fff4e4; padding: 11px;
                border-radius: 6px; font-size: 13px; }
            QLineEdit, QSpinBox { background: white; border-radius: 5px;
                border: 1px solid #bdccdf; padding: 6px; }
            QLineEdit:focus, QSpinBox:focus { border-color: #225bd8; }
            QScrollArea, QWidget#markbody { background: white; border: none; }
        """)
        root = QVBoxLayout(self)
        root.setSpacing(0)
        root.setContentsMargins(0, 0, 0, 0)
        bar = QFrame(objectName="bar")
        head = _row(bar, 14)
        icon = QLabel()
        icon.setPixmap(glyph("mark", "#7650c3", 24).pixmap(24, 24))
        head.addWidget(icon)
        brand = _label("标注与遮盖", "brand")
        brand.setWordWrap(False)
        head.addWidget(brand)
        head.addSpacing(10)
        self.open_btn = _button("打开文件", self.open_file)
        head.addWidget(self.open_btn)
        head.addSpacing(8)
        self.tab = {}
        group = QButtonGroup(self)
        for key, title in TOOLS.items():
            button = _button(title, lambda checked=False, k=key: self.choose_tool(k), "marktab")
            button.setCheckable(True)
            group.addButton(button)
            self.tab[key] = button
            head.addWidget(button)
        head.addStretch()
        self.undo_btn = _button("撤销", self.undo)
        self.redo_btn = _button("重做", self.redo)
        self.undo_btn.setToolTip("撤销上次操作  Ctrl+Z")
        self.redo_btn.setToolTip("重做上次操作  Ctrl+Y")
        head.addWidget(self.undo_btn)
        head.addWidget(self.redo_btn)
        root.addWidget(bar)
        center = _row(pad=14)
        center.setSpacing(12)
        root.addLayout(center, 1)
        left = QFrame(objectName="panel")
        work = QVBoxLayout(left)
        work.setContentsMargins(12, 8, 12, 8)
        work.setSpacing(8)
        tools = _row()
        self.title = _label("选择一份文件开始", "")
        self.title.setWordWrap(False)
        self.title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        tools.addWidget(self.title, 1)
        self.view = MarkView(self)
        self.zoom_buttons = []
        for text, task in [("−", lambda: self.view.zoom(.8)), ("＋", lambda: self.view.zoom(1.25)),
                           ("100%", self.view.native_zoom), ("适应页面", self.view.fit_page)]:
            button = _button(text, task, "zoom")
            button.setAccessibleName({"−": "缩小", "＋": "放大"}.get(text, text))
            self.zoom_buttons.append(button)
            tools.addWidget(button)
        work.addLayout(tools)
        self.canvas = QStackedWidget()
        empty = QWidget()
        intro = QVBoxLayout(empty)
        intro.setSpacing(14)
        intro.addStretch()
        graphic = QLabel()
        graphic.setPixmap(glyph("mark", "#7650c3", 48).pixmap(48, 48))
        intro.addWidget(graphic, 0, CENTER)
        intro.addWidget(_label("拖入要处理的文件", "hero"), 0, CENTER)
        formats = _label("支持单份 PDF 或 JPG、PNG、HEIC、HEIF 图片")
        formats.setWordWrap(False)
        intro.addWidget(formats, 0, CENTER)
        choose = _button("选择文件", self.open_file, "accent")
        choose.setIcon(glyph("folder", "#ffffff"))
        intro.addWidget(choose, 0, CENTER)
        intro.addStretch()
        self.canvas.addWidget(empty)
        self.canvas.addWidget(self.view)
        work.addWidget(self.canvas, 1)
        self.nav = QWidget()
        pages = _row(self.nav)
        self.prev_btn = _button("上一页", lambda: self.page(self.index-1))
        self.next_btn = _button("下一页", lambda: self.page(self.index+1))
        self.number = QSpinBox()
        self.number.setMinimum(1)
        self.number.setKeyboardTracking(False)
        self.number.setAccessibleName("跳至页码")
        self.number.valueChanged.connect(lambda n: self.page(n-1))
        self.total = _label("/ 1")
        pages.addWidget(self.prev_btn)
        pages.addWidget(self.number)
        pages.addWidget(self.total)
        pages.addWidget(self.next_btn)
        pages.addStretch()
        self.gestures = _label("Ctrl+滚轮缩放  ·  Alt+拖动平移")
        self.gestures.setWordWrap(False)
        pages.addWidget(self.gestures)
        work.addWidget(self.nav)
        center.addWidget(left, 1)
        side = QFrame(objectName="panel")
        side.setFixedWidth(296)
        box = QVBoxLayout(side)
        box.setContentsMargins(14, 12, 14, 14)
        box.setSpacing(10)
        self.heading = _label("", "title")
        box.addWidget(self.heading)
        self.scroll = scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.panels = QStackedWidget()
        scroll.setWidget(self.panels)
        self._panels()
        box.addWidget(scroll, 1)
        self.count = _label("")
        box.addWidget(self.count)
        self.delete_btn = _button("删除所选标注", self.remove_selected)
        box.addWidget(self.delete_btn)
        center.addWidget(side)
        footer = QFrame(objectName="bar")
        foot = _row(footer, 14)
        self.hint = _label("")
        self.hint.setMaximumHeight(42)
        foot.addWidget(self.hint, 1)
        self.discard_btn = _button("放弃编辑", self.discard)
        self.discard_btn.setToolTip("清空文件、标注、签名和撤销记录，保留原件与已导出文件")
        self.close_btn = _button("关闭", self.reject)
        self.export_btn = _button("导出副本", self.choose_export, "accent")
        self.export_btn.setIcon(glyph("export", "#ffffff"))
        foot.addWidget(self.discard_btn)
        foot.addWidget(self.close_btn)
        foot.addWidget(self.export_btn)
        root.addWidget(footer)
        for seq, action in [("Ctrl+S", self.export_btn.click), ("Ctrl+O", self.open_btn.click),
                            ("Ctrl+Z", self.undo_btn.click), ("Ctrl+Y", self.redo_btn.click),
                            ("PgDown", self.next_btn.click), ("PgUp", self.prev_btn.click)]:
            QShortcut(QKeySequence(seq), self, activated=action)

    def _panels(self):
        def section():
            panel = QWidget(objectName="markbody")
            body = QVBoxLayout(panel)
            body.setSpacing(10)
            body.setContentsMargins(0, 3, 5, 5)
            self.panels.addWidget(panel)
            return body

        body = section()
        body.addWidget(_label("在左侧页面按住鼠标拖出黑框，完整盖住敏感内容。", ""))
        body.addWidget(_label("拖动黑框可移位，选中后按 Delete 删除。需要叠加时按住 Shift 再画。"))
        body.addWidget(_label("导出后黑框内的像素将永久替换。请放大检查边缘，并逐页核对有无遗漏。", "risk"))
        self.mask_info = _label("")
        body.addWidget(self.mask_info)
        body.addStretch()

        body = section()
        body.addWidget(_label("在页面上斜向添加用途说明。"))
        self.water_text = QLineEdit()
        self.water_text.setPlaceholderText("例如　仅供内部核对")
        self.water_text.setMaxLength(48)
        self.water_text.setAccessibleName("水印文字")
        self.water_text.textChanged.connect(self.water_changed)
        body.addWidget(self.water_text)
        self.water_color = _color()
        self.water_color.setAccessibleName("水印颜色")
        body.addWidget(self.water_color)
        self.water_size = _slider(body, "大小", 18, 85, 46)
        self.opacity = _slider(body, "浓度", 5, 65, 22)
        self.repeat = QCheckBox("平铺水印")
        self.repeat.setChecked(True)
        self.all_pages = QCheckBox("应用到整份 PDF")
        self.all_pages.setChecked(True)
        body.addWidget(self.repeat)
        body.addWidget(self.all_pages)
        self.water_btn = _button("应用水印", self.watermark, "accent")
        body.addWidget(self.water_btn)
        self.clear_water = _button("移除本次水印", lambda: self.watermark(clear=True))
        self.clear_water.setToolTip("仅移除本次由轻扫添加的水印。")
        body.addWidget(self.clear_water)
        for signal in (self.water_color.currentIndexChanged, self.water_size.valueChanged,
                       self.opacity.valueChanged, self.repeat.toggled, self.all_pages.toggled):
            signal.connect(self.water_changed)
        body.addStretch()

        body = section()
        self.import_sign_btn = _button(" 导入签名图片", self.choose_signature, "accent")
        self.import_sign_btn.setIcon(glyph("folder", "#ffffff"))
        self.import_sign_btn.setToolTip("支持本机 PNG、JPG、HEIC 和 HEIF。最多 1.2 亿像素、256 MiB，单边最多 32000 像素。签名图片会缩小用于放置。")
        body.addWidget(self.import_sign_btn)
        body.addWidget(_label("单击页面放置签名，拖动调整位置。"))
        self.pad = SignaturePad()
        self.pad.changed.connect(self._signature_controls)
        body.addWidget(self.pad)
        strip = _row()
        self.pen = _color()
        self.pen.setAccessibleName("签名颜色")
        self.pen.currentIndexChanged.connect(self.change_ink)
        self.remove_white = QCheckBox("去白底")
        self.remove_white.toggled.connect(self._toggle_white)
        self.remove_white.hide()
        strip.addWidget(self.pen, 1)
        strip.addWidget(self.remove_white, 1)
        self.clear_sign_btn = _button("重写", self.reset_signature)
        strip.addWidget(self.clear_sign_btn)
        body.addLayout(strip)
        self.sign_size = _slider(body, "宽度 %", 5, 50, 22)
        self.sign_size.valueChanged.connect(self._resize_sign)
        self.sign_size.sliderReleased.connect(self._resize_sign)
        body.addWidget(_label("仅本次使用，不保存签名模板。手写或导入的签名图像不含数字证书。"))
        body.addStretch()

        body = section()
        body.addWidget(_label("输入批注，在左侧页面单击放置。可重复放置或拖动调整。"))
        self.note_text = QLineEdit()
        self.note_text.textChanged.connect(self._discard_state)
        self.note_text.setMaxLength(80)
        self.note_text.setPlaceholderText("输入一行批注")
        self.note_text.setAccessibleName("批注文字")
        body.addWidget(self.note_text)
        self.note_color = _color()
        self.note_color.setAccessibleName("批注颜色")
        body.addWidget(self.note_color)
        self.note_size = _slider(body, "大小", 10, 55, 23)
        body.addWidget(_label("浅黄底色会写入导出的副本。较长文字会自动缩小。"))
        body.addStretch()

    def water_changed(self):
        self._discard_state()
        ready = self.source is not None and bool(self.water_text.text().strip())
        self.water_btn.setEnabled(ready)
        self.clear_water.setEnabled(any(m.kind == "watermark" and
                                        (m.page == self.index or self.all_pages.isChecked()) for m in self.marks))
        if ready and self.tool == "watermark":
            self.hint.setText("点击「应用水印」更新预览。导出以页面上的实际效果为准。")

    def _read(self, operation, text):
        """Keep repainting while the codec runs; do not replace the old page on failure."""
        self.worker = worker = _ScanWorker(operation, self)
        dialog = QProgressDialog(text, "", 0, 0, self if self.isVisible() else self.parentWidget())
        dialog.setWindowTitle("轻扫")
        dialog.setCancelButton(None)
        dialog.setWindowModality(Qt.WindowModality.ApplicationModal)
        dialog.setWindowFlag(Qt.WindowType.WindowCloseButtonHint, False)
        dialog.setMinimumDuration(350)
        dialog.setMinimumWidth(320)
        loop = QEventLoop()
        worker.finished.connect(loop.quit)
        dialog.setValue(0)
        worker.start()
        try:
            loop.exec(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)
            worker.wait()
            ok, result = worker.outcome
            worker.outcome = None
            if not ok:
                raise result
            return result
        finally:
            self.worker = None
            worker.deleteLater()
            dialog.reset()
            dialog.deleteLater()

    def choose_signature(self):
        path, _ = QFileDialog.getOpenFileName(self, "导入签名图片", "", FORMATS)
        if path:
            self.import_signature(path)

    def import_signature(self, path):
        if self.worker:
            return
        try:
            pixels = self._read(lambda: load_signature(path), "正在读取签名图片…")
            # Keep an existing alpha channel as authored. For plain photos, try
            # separating the ink and let the user restore the paper if needed.
            white = bool(pixels[:, :, 3].min() == 255)
            try:
                frame = signature_frame(pixels, white)
            except ValueError:
                if not white:
                    raise
                white = False
                frame = signature_frame(pixels, False)
        except Exception as exc:
            self._warn(exc, "无法导入签名图片，请检查格式、文件大小和读取权限。")
            return
        self.remove_white.blockSignals(True)
        self.remove_white.setChecked(white)
        self.remove_white.blockSignals(False)
        self.select(None)
        self.pad.set_picture(pixels, frame)
        self.hint.setText("请核对图片是否只有签名。单击页面放置，选中后可调节宽度。"
                          if self.source else "签名已就绪。打开要签名的文件，再单击页面放置。")

    def _signature_controls(self):
        imported = self.pad.imported is not None
        self.pen.setVisible(not imported)
        self.remove_white.setVisible(imported)
        self.clear_sign_btn.setText("清除图片" if imported else "重写")
        self.import_sign_btn.setText(" 更换签名图片" if imported else " 导入签名图片")
        self.select(None)
        self._discard_state()

    def _toggle_white(self, checked):
        if self.pad.original is None:
            return
        try:
            frame = signature_frame(self.pad.original, checked)
        except Exception as exc:
            self.remove_white.blockSignals(True)
            self.remove_white.setChecked(not checked)
            self.remove_white.blockSignals(False)
            self._warn(exc, "无法处理背景，请换一张签名图片。")
            return
        self.pad.set_picture(self.pad.original, frame)
        self.hint.setText("新设置用于下一次放置，页面上已有的签名保持不变。")

    def reset_signature(self):
        if self.pad.imported is not None:
            self.pad.set_picture()
        else:
            self.pad.clear()
        self.hint.setText("签名区已重置。已放置的签名可以选中后删除。")

    def _sign_rect(self, image, pos):
        w, h = int(self.view.bounds.width()), int(self.view.bounds.height())
        scale = min(w * self.sign_size.value() / 100 / image.width(), h * .6 / image.height())
        rect = QRectF(0, 0, image.width() * scale, image.height() * scale)
        rect.moveCenter(pos)
        return _constrain(rect, self.view.bounds)

    def _resize_sign(self):
        mark = self.selected
        if not mark or mark.kind != "sign" or self.sign_size.isSliderDown():
            return
        rect = self._sign_rect(mark.signature, mark.rect.center())
        if rect != mark.rect:
            new = replace(mark, rect=rect)
            self.commit(tuple(new if m is mark else m for m in self.marks), new)

    def change_ink(self):
        self.pad.color = self.pen.currentData()
        self.pad.update()

    def choose_tool(self, key):
        self.tool = key
        self.tab[key].setChecked(True)
        self.panels.setCurrentIndex(list(TOOLS).index(key))
        for i in range(self.panels.count()):
            policy = QSizePolicy.Policy.Preferred if i == self.panels.currentIndex() else QSizePolicy.Policy.Ignored
            self.panels.widget(i).setSizePolicy(QSizePolicy.Policy.Preferred, policy)
        self.panels.updateGeometry()
        self.heading.setText(TOOLS[key])
        self.scroll.verticalScrollBar().setValue(0)
        self.select(None)
        self.refresh()
        if key in ("watermark", "note"):
            (self.water_text if key == "watermark" else self.note_text).setFocus()

    def _discard_state(self):
        self.discard_btn.setEnabled(bool(self.source or self.note_text.text() or self.water_text.text()
                                         or self.pad.strokes or self.pad.imported is not None))

    def refresh(self):
        self._discard_state()
        active = self.source is not None
        pages = self.source.count if active else 0
        self.canvas.setCurrentIndex(int(active))
        self.nav.setVisible(active)
        for button in self.zoom_buttons:
            button.setVisible(active)
        for control in (self.prev_btn, self.number, self.total, self.next_btn):
            control.setVisible(pages > 1)
        self.undo_btn.setEnabled(bool(self.history))
        self.redo_btn.setEnabled(bool(self.future))
        self.export_btn.setEnabled(active and bool(self.marks))
        self.prev_btn.setEnabled(self.index > 0)
        self.next_btn.setEnabled(self.index + 1 < pages)
        self.count.setText(f"本页 {sum(m.page == self.index for m in self.marks)} 处标注" if active else "文件仅在本机处理")
        self.hint.setToolTip("")
        self.all_pages.setVisible(pages > 1)
        self.water_btn.setEnabled(active and bool(self.water_text.text().strip()))
        self.clear_water.setEnabled(any(m.kind == "watermark" and
                                        (m.page == self.index or self.all_pages.isChecked()) for m in self.marks))
        self.mask_info.setVisible(active)
        self.mask_info.setText(f"本页已遮盖 {sum(m.kind == 'redact' and m.page == self.index for m in self.marks)} 处")
        self.delete_btn.setVisible(active and self.tool != "watermark")
        self.delete_btn.setEnabled(self.selected is not None)
        if not active:
            hint = "原件保持不变。关闭窗口后不保存编辑记录或签名。"
        elif self.source.pdf_width_mm is not None:
            hint = f"PDF 页宽 {self.source.pdf_width_mm:g} 毫米，高度按比例调整。标注后保留原像素，无损写入 PDF。"
        elif self.source.full_size:
            hint = "导出 PDF 时保留原像素，按 300 dpi 设置页面尺寸。标注会直接写入图片。"
        else:
            hint = "PDF 副本保留页面尺寸和标注后的外观，原有文字层与附件都会移除。"
        self.hint.setText(hint)

    def open_file(self):
        path, _ = QFileDialog.getOpenFileName(self, "打开文件", "", "图片或 PDF (*.jpg *.jpeg *.png *.heic *.heif *.pdf)")
        if path:
            self.load(path)

    def _can_leave(self):
        from .widgets import confirm_discard
        return not self.worker and (self.marks == self.saved or confirm_discard(
            self, "将放弃当前文件尚未导出的标注和本次签名。"))

    def discard(self):
        from .widgets import confirm_discard
        if self.worker or not self.discard_btn.isEnabled():
            return
        if not confirm_discard(self, "将清空当前文件、全部标注、签名和撤销记录。"):
            return
        self.source = self.base = self.selected = None
        self.marks = self.saved = ()
        self.history.clear()
        self.future.clear()
        self.index = 0
        self.view.clear()
        self.number.blockSignals(True)
        self.number.setRange(1, 1)
        self.number.setValue(1)
        self.number.blockSignals(False)
        self.total.setText("/ 1")
        self.gestures.setText("Ctrl+滚轮缩放  ·  Alt+拖动平移")
        self.title.setText("选择一份文件开始")
        self.title.setToolTip("")
        self.pad.clear()
        self.remove_white.setChecked(False)
        self.water_text.setText("")
        self.note_text.setText("")
        self.refresh()
        self.open_btn.setFocus()

    def load(self, path=None, image=None, *, pdf_width_mm=None):
        if not self._can_leave():
            return
        replacing = self.source is not None
        try:
            def read():
                item = Source.load(path, image, pdf_width_mm=pdf_width_mm)
                return item, item.frame if item.frame is not None else item.page(0)[0]
            source, frame = self._read(read, "正在读取文件并生成预览…")
            if frame.isNull():
                raise MarkError("无法加载当前页面。")
        except Exception as exc:
            self._warn(exc, "无法读入文件。请检查格式、权限或可用内存。")
            return
        self.source = source
        self.marks = self.saved = ()
        self.history.clear()
        self.future.clear()
        self.index = 0
        self.number.blockSignals(True)
        self.number.setRange(1, source.count)
        self.number.setValue(1)
        self.number.blockSignals(False)
        self.total.setText(f"/ {source.count}")
        title = source.path.name if source.path else "当前扫描页"
        self.title.setText(self.title.fontMetrics().elidedText(title, Qt.TextElideMode.ElideMiddle, 300))
        self.title.setToolTip(str(source.path or title))
        if source.full_size:
            w, h = source.full_size
            self.gestures.setText(f"{w} × {h} 像素   ·   Ctrl+滚轮缩放   ·   Alt+拖动平移")
        else:
            self.gestures.setText("Ctrl+滚轮缩放  ·  Alt+拖动平移")
        self.base = frame
        if replacing:
            self.pad.clear()
            self.note_text.setText("")
            self.water_text.setText("")
        self.select(None)
        self.refresh()
        self.view.display(frame, reset=True)

    def page(self, index):
        if self.worker or not self.source or not 0 <= index < self.source.count or index == self.index:
            return False
        try:
            frame = self.source.page(index)[0]
            preview = compose(frame, self.marks, index, self.source.full_size)
        except Exception as exc:
            self._warn(exc, "此页无法打开，请检查 PDF。")
            self.number.blockSignals(True)
            self.number.setValue(self.index + 1)
            self.number.blockSignals(False)
            return False
        self.index = index
        self.base = frame
        self.number.setValue(index+1)
        self.select(None)
        self.view.display(preview, reset=True)
        self.refresh()
        return True

    def select(self, mark):
        # Synchronize the slider without mutating a previously placed signature.
        self.selected = None
        if mark is not None and mark.kind == "sign":
            self.sign_size.setValue(round(mark.rect.width() * 100 / self.view.bounds.width()))
        self.selected = mark
        self.delete_btn.setEnabled(mark is not None)
        self.view.viewport().update()

    def remove_selected(self):
        if self.selected is not None:
            self.commit(tuple(m for m in self.marks if m is not self.selected))

    def add(self, mark):
        self.commit(self.marks + (mark,), mark)

    def commit(self, marks, selected=None, *, mode="edit"):
        if self.worker or not self.source:
            return
        try:
            preview = compose(self.base, marks, self.index, self.source.full_size)
        except Exception as exc:
            self._warn(exc, "无法生成预览，请检查可用内存。")
            return
        if mode == "edit":
            self.history.append((self.index, self.marks))
            self.future.clear()
        elif mode == "undo":
            self.future.append((self.index, self.marks))
            self.history.pop()
        else:
            self.history.append((self.index, self.marks))
            self.future.pop()
        self.marks = marks
        self.select(selected)
        self.view.display(preview)
        self.refresh()

    def _step(self, stack, mode):
        if stack and not self.worker:
            index, marks = stack[-1]
            if self.index == index or self.page(index):
                self.commit(marks, mode=mode)

    def undo(self):
        self._step(self.history, "undo")

    def redo(self):
        self._step(self.future, "redo")

    def watermark(self, checked=False, *, clear=False):
        text = self.water_text.text().strip()
        if not self.source or (not clear and not text):
            return
        pages = range(self.source.count) if self.all_pages.isChecked() else [self.index]
        marks = [m for m in self.marks if m.kind != "watermark" or m.page not in pages]
        if not clear:
            marks.extend(Mark("watermark", i, QRectF(), text, self.water_color.currentData(),
                              self.water_size.value(), self.opacity.value(), self.repeat.isChecked()) for i in pages)
        self.commit(tuple(marks))
        action = '移除' if clear else '添加'
        self.hint.setText(f'已为 {len(pages)} 页{action}水印。可在导出前撤销。')

    def place(self, pos):
        w, h = int(self.view.bounds.width()), int(self.view.bounds.height())
        if self.tool == "sign":
            image = self.pad.image()
            if not image or image.isNull():
                self.hint.setText("请先导入签名图片或在右侧手写签名，再单击页面放置。")
                return
            self.add(Mark("sign", self.index, self._sign_rect(image, pos), signature=image))
        else:
            text = self.note_text.text().strip()
            if not text:
                self.hint.setText("请先在右侧输入批注内容。")
                self.note_text.setFocus()
                return
            try:
                rect, px = note_rect(text, self.note_size.value(), w, h)
            except MarkError as exc:
                self._warn(exc, "")
                return
            rect.moveTopLeft(pos)
            self.add(Mark("note", self.index, _constrain(rect, self.view.bounds), text, self.note_color.currentData(), px))

    def choose_export(self):
        if not self.source or self.worker or not self.marks:
            return
        masks = [m for m in self.marks if m.kind == "redact"]
        if masks and QMessageBox.question(
            self, "核对遮盖范围", f"共 {self.source.count} 页，其中 {len({m.page for m in masks})} 页有 {len(masks)} 处遮盖。"
            "\n请确认敏感信息均已完整盖住，未框选的内容仍可见。导出副本后黑框不能撤销。\n\n确认继续导出？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
            return
        src = self.source
        base = src.path or Path(QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DocumentsLocation)) / "扫描件"
        title = base.stem + ("-已遮盖" if masks else "-标注")
        formats = ["PDF (*.pdf)"]
        if src.count == 1:
            formats.extend(["PNG (*.png)", "JPG (*.jpg *.jpeg)"])
            if not src.pdf and src.pdf_width_mm is None:
                formats[:2] = formats[1::-1]
        name, fmt = QFileDialog.getSaveFileName(self, "另存副本", str(base.parent / title), ";;".join(formats),
                                                 options=QFileDialog.Option.DontConfirmOverwrite)
        if not name:
            return
        suffix = {"PNG": ".png", "JPG": ".jpg", "PDF": ".pdf"}[fmt[:3]]
        path = Path(name)
        if not (suffix == ".jpg" and path.suffix.lower() == ".jpeg"):
            path = path.with_suffix(suffix)
        self.start_export(path)

    def start_export(self, path):
        if self.worker or not self.source or not self.marks:
            return
        self.worker = ExportWorker(self.source, self.marks, path, self)
        if not self.source.full_size:
            self.worker.step.connect(lambda n: self.hint.setText(f"正在合并第 {n} / {self.source.count} 页的标注…"))
        self.worker.finished.connect(self._exported)
        self.hint.setText("正在按原像素分块写入新副本…" if self.source.full_size else "正在写入新副本…")
        self.export_btn.setText("正在导出…")
        self.setEnabled(False)
        self.worker.start()

    def _exported(self):
        worker = self.worker
        worker.deleteLater()
        self.worker = None
        self.setEnabled(True)
        self.export_btn.setText("导出副本")
        self.refresh()
        if worker.error is not None:
            self._warn(worker.error, "导出失败。请检查源文件、写入权限或可用空间。")
        else:
            self.saved = self.marks
            if self.source.path is None:
                self.scan_exported.emit(any(m.kind == 'redact' for m in self.marks))
            path = worker.args[-1]
            self.hint.setText(self.hint.fontMetrics().elidedText(f"已导出至 {path}", Qt.TextElideMode.ElideMiddle, self.width()-300))
            self.hint.setToolTip(str(path))

    def _warn(self, exc, fallback):
        QMessageBox.warning(self, "轻扫", str(exc) if isinstance(exc, ValueError) else fallback)

    def dragEnterEvent(self, event):
        urls = event.mimeData().urls()
        if not self.worker and len(urls) == 1 and urls[0].isLocalFile() and not urls[0].host():
            event.acceptProposedAction()

    def dropEvent(self, event):
        urls = event.mimeData().urls()
        if not self.worker and len(urls) == 1 and urls[0].isLocalFile() and not urls[0].host():
            event.acceptProposedAction()
            self.load(urls[0].toLocalFile())

    def done(self, result):
        if self._can_leave():
            self.view.details.detach()
            super().done(result)

    def closeEvent(self, event):
        if self.worker:
            event.ignore()
        else:
            super().closeEvent(event)
