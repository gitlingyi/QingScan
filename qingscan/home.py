"""Task-oriented start page for the native desktop trial."""
from PySide6.QtCore import Qt, QSize, QRectF, QPointF
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen, QPixmap, QPolygonF
from PySide6.QtWidgets import (
    QAbstractButton, QFrame, QGridLayout, QPushButton, QSizePolicy, QWidget,
)

from qingscan.widgets import row, column, label, button, glyph
from workspace_core.scanning import load_scan_image, scan_image
from workspace_core.scanner_ui import _display_image


class Example(QAbstractButton):
    """Show actual before / after pixels from the built-in test page."""
    def __init__(self, sample):
        super().__init__()
        self.setAccessibleName("打开示例，试试调整四角")
        self.setToolTip("用这张样书交接单试试扫描")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setMinimumWidth(280)
        self.points = [(275, 65), (1415, 220), (1310, 1970), (60, 1700)]
        with load_scan_image(sample) as im:
            im.thumbnail((490, 654))
            self.before = QPixmap.fromImage(_display_image(im))
            quad = [(x * im.width / 1490, y * im.height / 2050) for x, y in self.points]
            with scan_image(im, quad) as after:
                self.after = QPixmap.fromImage(_display_image(after))

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform)
        size = min(self.width()/426, self.height()/280)
        p.translate(self.width()/2, self.height()/2)
        p.scale(size, size)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(75, 125, 212, 50))
        for y in range(-105, 106, 15):
            for x in range(-188, 189, 15):
                p.drawEllipse(QPointF(x, y), 1.1, 1.1)
        for before in (True, False):
            p.save()
            p.translate(-78 if before else 72, 3 if before else -4)
            p.rotate(-9 if before else 6)
            w, h = (138, 190) if before else (153, 210)
            box = QRectF(-w/2, -h/2, w, h)
            p.setPen(Qt.PenStyle.NoPen)
            for i in range(16, 0, -1):
                p.setBrush(QColor(30, 65, 125, 2 if i > 7 else 4))
                p.drawRoundedRect(box.adjusted(-i/2, -i/4, i/2, i*.7).translated(0, 5), 6+i/3, 6+i/3)
            p.setBrush(QColor("#ffffff"))
            p.drawRoundedRect(box.adjusted(-3, -3, 3, 3), 8, 8)
            path = QPainterPath()
            path.addRoundedRect(box, 5, 5)
            p.setClipPath(path)
            photo = self.before if before else self.after
            p.drawPixmap(box, photo, QRectF(photo.rect()))
            p.setClipping(False)
            if before:
                points = [QPointF(w*(x/1490-.5), h*(y/2050-.5)) for x,y in self.points]
                p.setPen(QPen(QColor("#73baff"), 1.6))
                p.setBrush(QColor(62, 132, 255, 22))
                p.drawPolygon(QPolygonF(points))
                p.setPen(QPen(QColor("#ffffff"), 1.6))
                p.setBrush(QColor("#2469e6"))
                for point in points:
                    p.drawEllipse(point, 3.7, 3.7)
            p.restore()
        p.setPen(QPen(QColor("#ffffff"), 3))
        p.setBrush(QColor("#104bc9" if self.underMouse() else "#225bd8"))
        p.drawEllipse(QPointF(-5, 0), 19, 19)
        p.setPen(QPen(QColor("#ffffff"), 2.3, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawLine(-12, 0, 2, 0)
        p.drawLine(-4, -6, 2, 0)
        p.drawLine(-4, 6, 2, 0)
        if self.hasFocus():
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QColor("#225bd8"), 2))
            p.drawEllipse(QPointF(-5, 0), 23, 23)
        p.end()


class ToolButton(QPushButton):
    def __init__(self, key, name, detail, ink, bg):
        super().__init__()
        self.key = key
        self.setObjectName("tool")
        self.setAccessibleName(name)
        self.setAccessibleDescription(detail)
        self.setToolTip("点击打开，也可以把文件拖到这里")
        self.setAutoDefault(False)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMinimumHeight(78)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        holder = QWidget(self)
        holder.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        body = row(self)
        body.addWidget(holder)
        group = row(holder, 16)
        group.setContentsMargins(20, 7, 16, 7)
        mark = label("")
        mark.setAlignment(Qt.AlignmentFlag.AlignCenter)
        mark.setPixmap(glyph(key, ink, 26).pixmap(26, 26))
        mark.setFixedSize(46, 46)
        mark.setStyleSheet(f"background-color: {bg}; border-radius: 13px;")
        group.addWidget(mark)
        text = column(gap=4)
        text.addStretch()
        text.addWidget(label(name, "toolName"))
        text.addWidget(label(detail, "muted"))
        text.addStretch()
        group.addLayout(text, 1)
        arrow = label("")
        arrow.setPixmap(glyph("arrow", "#6b84a6", 17).pixmap(17, 17))
        group.addWidget(arrow)


TOOLS = (
    ("ocr", "文字识别", "提取图片或 PDF 中的中英文，校对并复制", "#225bd8", "#e9f1ff"),
    ("pdf", "整理 PDF", "合并、拆分、删页、调序、旋转与压缩", "#ce533d", "#fff1ec"),
    ("id", "证件拼页", "正反面排在一张 A4 纸上，可加用途水印", "#087f72", "#ddf6ef"),
    ("mark", "标注与遮盖", "永久遮盖敏感内容，添加签名、水印或批注", "#7650c3", "#f1ebff"),
)


def start_page(window, sample):
    page = QWidget()
    surround = row(page)
    surround.setAlignment(Qt.AlignmentFlag.AlignHCenter)
    main = QWidget()
    main.setMaximumWidth(1180)
    main.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
    surround.addWidget(main, 1)
    body = column(main, 12)
    body.setContentsMargins(34, 16, 34, 18)
    body.addStretch(1)
    window.drop = QFrame(objectName="drop")
    hero = row(window.drop, 12)
    hero.setContentsMargins(38, 6, 18, 6)
    left = column(gap=9)
    left.addStretch(1)
    left.addWidget(label("照片扫描", "hero"))
    left.addWidget(label("拖入纸张照片，自动裁边、拉正并提亮", "guide"))
    left.addSpacing(9)
    controls = row(gap=12)
    window.choose = button(" 选择照片", window._choose_photo, "accent", "选择本机照片   Ctrl+O")
    window.choose.setIcon(glyph("folder", "white"))
    window.choose.setIconSize(QSize(19, 19))
    window.example = button("试用示例", lambda: window.load_path(sample))
    for item in (window.choose, window.example):
        item.setFixedSize(136, 42)
        controls.addWidget(item)
    controls.addStretch()
    left.addLayout(controls)
    left.addWidget(label("JPG、PNG、HEIC / HEIF    ·    最多 100 页", "muted"))
    left.addStretch(1)
    hero.addLayout(left, 10)
    try:
        window.art = Example(sample)
    except (ValueError, OSError):
        window.art = QPushButton("选择照片")
        window.example.hide()
        window.example.setEnabled(False)
    window.art.clicked.connect(lambda: window.resume.click() if window.pages else
                               window.example.click() if window.example.isEnabled() else window._choose_photo())
    hero.addWidget(window.art, 10)
    window.drop.setMinimumHeight(210)
    window.drop.setMaximumHeight(345)
    body.addWidget(window.drop, 14)
    headline = row()
    headline.addWidget(label("文档工具", "section"))
    headline.addStretch()
    headline.addWidget(label("也可以把文件直接拖到对应工具上", "muted"))
    body.addLayout(headline)
    tiles = QGridLayout()
    tiles.setSpacing(12)
    window.tiles = {}
    for index, spec in enumerate(TOOLS):
        action = ToolButton(*spec)
        action.clicked.connect(lambda _, key=spec[0]: window.tool(key))
        window.tiles[spec[0]] = action
        action.setMaximumHeight(116)
        tiles.addWidget(action, index//2, index%2)
    body.addLayout(tiles, 10)
    body.addStretch(1)
    return page
