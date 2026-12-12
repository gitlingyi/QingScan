"""Shared Qt controls and high-DPI paper preview for QingScan."""
from PySide6.QtCore import Qt, QSize, QRectF, QPointF
from PySide6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap, QTransform, QPainterPath
from PySide6.QtWidgets import (
    QComboBox, QGraphicsPixmapItem, QHBoxLayout, QLabel, QMessageBox, QPushButton, QVBoxLayout,
)
from workspace_core.scanner_ui import ScanImageView


def row(parent=None, gap=8):
    layout = QHBoxLayout(parent)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(gap)
    return layout


def column(parent=None, gap=8):
    layout = QVBoxLayout(parent)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(gap)
    return layout


def label(text, name=""):
    widget = QLabel(text)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setObjectName(name)
    return widget


def button(title, action, name="", tip=""):
    widget = QPushButton(title)
    widget.setAutoDefault(False)
    widget.setCursor(Qt.CursorShape.PointingHandCursor)
    widget.setObjectName(name)
    widget.setToolTip(tip)
    widget.clicked.connect(action)
    return widget


class PaperView(ScanImageView):
    """Downsample previews for the screen without changing crop coordinates."""
    _image = None

    def set_image(self, image, size):
        self._image = image
        super().set_image(image, size)

    def clear_image(self):
        self._image = None
        super().clear_image()

    def fit_image(self):
        super().fit_image()
        self._resample()

    def zoom(self, factor):
        super().zoom(factor)
        self._resample()

    def native_zoom(self):
        if not self.image_size:
            return
        center = self.mapToScene(self.viewport().rect().center())
        self._fit = False
        scale = 1 / self.devicePixelRatioF()
        self.setTransform(QTransform.fromScale(scale, scale))
        self.centerOn(center)
        self._resample()

    def _resample(self):
        if self._image is None or not self.image_size:
            return
        item = next((it for it in self.scene().items() if isinstance(it, QGraphicsPixmapItem) and it.zValue() == 0), None)
        if item is None:
            return
        w, h = self.image_size
        zoom = self.transform().m11() * self.devicePixelRatioF()
        target = QSize(min(self._image.width(), max(1, round(w * zoom))),
                       min(self._image.height(), max(1, round(h * zoom))))
        if target == item.pixmap().size():
            return
        pix = self._image.scaled(target, Qt.AspectRatioMode.IgnoreAspectRatio,
                                 Qt.TransformationMode.SmoothTransformation)
        item.setPixmap(QPixmap.fromImage(pix))
        item.setTransform(QTransform.fromScale(w / pix.width(), h / pix.height()))


def glyph(name, color="#2559b8", size=20):
    """Use the same pen weight and shapes in the launcher and the editor."""
    pix = QPixmap(size * 3, size * 3)
    pix.fill(Qt.GlobalColor.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.scale(size * 3 / 24, size * 3 / 24)
    p.setPen(QPen(QColor(color), 1.75, Qt.PenStyle.SolidLine,
                  Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))

    def line(x, y, *pairs):
        path = QPainterPath(QPointF(x, y))
        for a, b in zip(pairs[::2], pairs[1::2]):
            path.lineTo(a, b)
        p.drawPath(path)

    if name == "ocr":
        for x, y, h, v in ((3, 3, 4, 4), (21, 3, -4, 4), (3, 21, 4, -4), (21, 21, -4, -4)):
            line(x+h, y, x, y, x, y+v)
        line(8, 9, 8, 7.5, 16, 7.5, 16, 9)
        line(12, 7.5, 12, 16.5)
        line(10, 16.5, 14, 16.5)
    elif name == "pdf":
        line(7, 18, 7, 2, 16, 2, 21, 7, 21, 18, 7, 18)
        line(16, 2, 16, 7, 21, 7)
        line(3, 6, 3, 22, 17, 22)
        line(11, 10, 17, 10)
        line(11, 13.5, 15, 13.5)
    elif name == "id":
        p.drawRoundedRect(QRectF(2, 5, 20, 14), 2.3, 2.3)
        p.drawEllipse(QPointF(8, 10), 1.9, 1.9)
        p.drawArc(QRectF(4.8, 13.7, 6.4, 5), 16*12, 16*156)
        line(14, 10, 19, 10)
        line(14, 14, 17, 14)
    elif name == "mark":
        line(7, 17, 8, 13, 18, 3, 21, 6, 11, 16, 7, 17)
        line(15.5, 5.5, 18.5, 8.5)
        line(11, 4, 3, 4, 3, 21, 20, 21, 20, 13)
    elif name == "lock":
        p.drawRoundedRect(QRectF(5, 10, 14, 11), 2.5, 2.5)
        p.drawArc(QRectF(8, 3, 8, 10), 0, 180*16)
        line(8, 8, 8, 10)
        line(16, 8, 16, 10)
        line(12, 14, 12, 17)
    elif name == "arrow":
        line(9, 6, 15, 12, 9, 18)
    elif name == "back":
        line(10, 5, 3, 12, 10, 19)
        line(3, 12, 21, 12)
    elif name == "folder":
        line(3, 18, 3, 5, 9, 5, 11, 8, 20, 8, 20, 10)
        line(3, 19, 6, 11, 22, 11, 19, 19, 3, 19)
    elif name == "export":
        line(4, 14, 4, 20, 20, 20, 20, 14)
        line(12, 3, 12, 15)
        line(7, 10, 12, 15, 17, 10)
    p.end()
    pix.setDevicePixelRatio(3)
    return QIcon(pix)


class Choice(QComboBox):
    """Consistent arrow, even on Windows themes with bevelled combo controls."""
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.setStyleSheet("QComboBox::drop-down { border: none; width: 25px; }")
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def paintEvent(self, event):
        super().paintEvent(event)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(QPen(QColor("#526882"), 1.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        x, y = self.width() - 16, self.height() // 2
        p.drawLine(x - 4, y - 2, x, y + 2)
        p.drawLine(x, y + 2, x + 4, y - 2)
        p.end()


def confirm_discard(parent, detail):
    """No file deletion. Enter, Escape or dismissing the prompt keeps the work."""
    prompt = QMessageBox(parent)
    prompt.setWindowTitle("放弃编辑  ·  轻扫")
    prompt.setTextFormat(Qt.TextFormat.PlainText)
    prompt.setIcon(QMessageBox.Icon.Question)
    prompt.setText("确定放弃当前编辑吗？")
    prompt.setInformativeText(detail + "\n原件和已导出的副本都会保留。")
    keep = prompt.addButton("继续编辑", QMessageBox.ButtonRole.RejectRole)
    discard = prompt.addButton("放弃编辑", QMessageBox.ButtonRole.DestructiveRole)
    discard.setStyleSheet("QPushButton { color: #b12a29; border-color: #deaaa9; }")
    prompt.setDefaultButton(keep)
    prompt.setEscapeButton(keep)
    prompt.exec()
    return prompt.clickedButton() is discard
