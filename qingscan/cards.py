"""Two locally corrected card photos on one 300 dpi A4 sheet."""
from dataclasses import dataclass
from hashlib import file_digest
from pathlib import Path
import math

import cv2
import numpy as np
from PIL import Image
from PySide6.QtCore import Qt, QTimer, QRect, QRectF
from PySide6.QtGui import QColor, QFont, QFontMetrics, QImage, QPainter, QPen
from PySide6.QtWidgets import (
    QDialog, QFileDialog, QFrame, QLineEdit, QMessageBox, QStackedWidget, QWidget,
)
from qingscan.widgets import PaperView, button, column, glyph, label, row, confirm_discard
from qingscan.photos import PHOTO_FILTER, PHOTO_SUFFIXES, read_photo
from qingscan.detail import DetailLayer, pil_region
from workspace_core.scanner_ui import _ScanWorker
from workspace_core.scanning import (
    MAX_FILE_BYTES, ScanError, default_corners, detect_document_corners,
    export_scan, validate_corners,
)


def px(mm):
    return round(mm * 300 / 25.4)


SHEET = (px(210), px(297))
CARD = (px(85.6), px(54))
SIDES = ("正面", "反面")


def _map_points(points, source_size, target_size):
    sx, sy = [(b-1) / max(1, a-1) for a, b in zip(source_size, target_size)]
    return [(min(x*sx, target_size[0]-1), min(y*sy, target_size[1]-1)) for x,y in points]


@dataclass
class Side:
    """Keep editable geometry in original pixels, with only a small overview resident."""
    file: Path
    digest: str
    pixels: Image.Image
    points: list
    suggested: list | None
    size: tuple[int, int]
    turns: int = 0
    detail: Image.Image | None = None
    failed: bool = False

    def release_detail(self):
        if self.detail is not None:
            self.detail.close()
            self.detail = None

    def close(self):
        self.release_detail()
        self.pixels.close()

    def turn(self):
        w, h = self.size
        def right(points):
            return [(h-1-y, x) for x,y in (points[-1:] + points[:-1])]
        rotated = self.pixels.transpose(Image.Transpose.ROTATE_270)
        self.pixels.close()
        self.pixels = rotated
        self.points = right(self.points)
        self.size = h, w
        self.turns = (self.turns + 1) % 4
        if self.suggested:
            self.suggested = right(self.suggested)

    def landscape(self):
        a,b,c,d = self.points
        return math.dist(a,b)+math.dist(c,d) >= math.dist(a,d)+math.dist(b,c)

    def verify(self):
        if self.file.stat().st_size > MAX_FILE_BYTES:
            raise ScanError("原照片已变更，请重新选择。")
        with self.file.open("rb") as fp:
            if file_digest(fp, "sha256").hexdigest() != self.digest:
                raise ScanError(f"「{self.file.name}」内容已改变，请重新选择照片。")

    def read_detail(self):
        image, _ = read_photo(self.file, self.digest)
        if image.size != (self.size[::-1] if self.turns % 2 else self.size):
            image.close()
            raise ScanError("照片尺寸已改变，请重新选择。")
        return image

    def _crop(self, box):
        """Rotate only the requested crop, never a second full 120 MP raster."""
        x0, y0, x1, y1 = box
        w, h = self.size
        for _ in range(self.turns):
            x0, y0, x1, y1 = y0, w-x1, y1, w-x0
            w, h = h, w
        part = self.detail.crop((x0, y0, x1, y1))
        if not self.turns:
            return part
        with part:
            return part.transpose((None, Image.Transpose.ROTATE_270, Image.Transpose.ROTATE_180,
                                   Image.Transpose.ROTATE_90)[self.turns])

    def region(self, box):
        if not self.turns:
            return pil_region(self.detail, box)
        with self._crop(box) as part:
            data = part.tobytes()
            return QImage(data, part.width, part.height, part.width*3, QImage.Format.Format_RGB888).copy()

    def needs_detail(self):
        corners = validate_corners(self.points, self.size)
        if not self.landscape():
            raise ScanError("请将证件旋转到横向，再检查四角。")
        if self.size == self.pixels.size:
            return False
        a,b,c,d = _map_points(corners, self.size, self.pixels.size)
        # The 300 dpi card has a fixed output size. Reload only if the overview
        # would lose pen strokes inside a small or strongly skewed selection.
        return (min(math.dist(a,b), math.dist(c,d)) < CARD[0] * 1.35
                or min(math.dist(a,d), math.dist(b,c)) < CARD[1] * 1.35)

    @staticmethod
    def _warp(source, corners):
        # Supersample when reducing a large selection to suppress line aliasing.
        w, h = CARD
        large = math.dist(corners[0], corners[1]) >= w * 1.5
        size = (w*2, h*2) if large else CARD
        matrix = cv2.getPerspectiveTransform(np.float32(corners), np.float32(default_corners(*size)))
        array = cv2.warpPerspective(np.asarray(source), matrix, size,
                                    flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)
        if large:
            array = cv2.resize(array, CARD, interpolation=cv2.INTER_AREA)
        return QImage(array.data, *CARD, w*3, QImage.Format.Format_RGB888).copy()

    def render(self):
        if not self.needs_detail():
            return self._warp(self.pixels, _map_points(self.points, self.size, self.pixels.size))
        temporary = self.detail is None
        if temporary:
            self.detail = self.read_detail()
        try:
            # Map output pixels back to the exact native quadrilateral. For
            # very skewed cards read short output strips instead of a huge box.
            matrix = cv2.getPerspectiveTransform(np.float32(default_corners(*CARD)), np.float32(self.points))
            result = np.empty((CARD[1], CARD[0], 3), dtype=np.uint8)
            self._sample(result, matrix, 0, 0, *CARD)
            return QImage(result.data, *CARD, CARD[0]*3, QImage.Format.Format_RGB888).copy()
        finally:
            if temporary:
                self.release_detail()

    def _sample(self, output, matrix, x, y, w, h):
        edges = np.float64([[(x,y), (x+w-1,y), (x+w-1,y+h-1), (x,y+h-1)]])
        points = cv2.perspectiveTransform(edges, matrix)[0]
        x0, y0 = np.maximum(0, np.floor(points.min(axis=0)).astype(int)-2).tolist()
        x1, y1 = np.minimum(self.size, np.ceil(points.max(axis=0)).astype(int)+3).tolist()
        if (x1-x0) * (y1-y0) > 4_000_000 and max(w,h) > 1:
            if w >= h:
                self._sample(output, matrix, x, y, w//2, h)
                self._sample(output, matrix, x+w//2, y, w-w//2, h)
            else:
                self._sample(output, matrix, x, y, w, h//2)
                self._sample(output, matrix, x, y+h//2, w, h-h//2)
            return
        local = (np.float64([[1,0,-x0],[0,1,-y0],[0,0,1]]) @ matrix
                 @ np.float64([[1,0,x],[0,1,y],[0,0,1]]))
        with self._crop((x0,y0,x1,y1)) as patch:
            output[y:y+h, x:x+w] = cv2.warpPerspective(np.asarray(patch), local, (w,h),
                flags=cv2.WARP_INVERSE_MAP | cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)


def open_side(path):
    image, digest = read_photo(path)
    try:
        size = image.size
        image.thumbnail((3000, 3000), Image.Resampling.LANCZOS)
        found = detect_document_corners(image).corners
        points = _map_points(found, image.size, size) if found else default_corners(*size)
        item = Side(Path(path).resolve(), digest, image, points, list(points) if found else None, size)
        if not item.landscape():
            item.turn()
        return item
    except Exception:
        image.close()
        raise


def tile_with_watermark(photo, text):
    if not text:
        return photo
    result = photo.copy()
    painter = QPainter(result)
    try:
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        painter.translate(CARD[0] / 2, CARD[1] / 2)
        painter.rotate(-22)
        font = QFont("Microsoft YaHei UI")
        font.setBold(True)
        font.setPixelSize(72)
        line = QFontMetrics(font).horizontalAdvance(text)
        font.setPixelSize(min(72, max(14, int(72 * CARD[0] * .86 / max(1, line)))))
        painter.setFont(font)
        region = QRectF(-CARD[0]/2, -100, CARD[0], 200)
        painter.setPen(QColor(255,255,255,160))
        painter.drawText(region.translated(2, 2), Qt.AlignmentFlag.AlignCenter, text)
        painter.setPen(QColor(33, 63, 108, 112))
        painter.drawText(region, Qt.AlignmentFlag.AlignCenter, text)
    finally:
        painter.end()
    return result


def sheet(tiles, text, *, preview=False):
    """Same pixel positions and watermark for preview and final. Guides are preview-only."""
    if not preview and not all(tiles):
        raise ScanError("请先补齐并检查正反面照片。")
    # Zooming can reveal all output pixels, including the finest card text.
    page = QImage(*SHEET, QImage.Format.Format_RGB888)
    page.fill(QColor("white"))
    p = QPainter(page)
    try:
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        for i, image in enumerate(tiles):
            y = (SHEET[1] - px(30)) // 2 - CARD[1] if i == 0 else (SHEET[1] + px(30)) // 2
            area = QRect((SHEET[0]-CARD[0])//2, y, *CARD)
            if image is not None:
                p.drawImage(area, tile_with_watermark(image, text))
            else:
                p.setPen(QPen(QColor("#9eb6d9"), 9, Qt.PenStyle.DashLine))
                p.setBrush(QColor("#f2f6fc"))
                p.drawRoundedRect(area, 36, 36)
                f = p.font()
                f.setPixelSize(98)
                p.setFont(f)
                p.setPen(QColor("#496284"))
                p.drawText(area, Qt.AlignmentFlag.AlignCenter, SIDES[i])
    finally:
        p.end()
    return page


def write_page(sides, tiles, stamp, destination):
    for item in sides:
        item.verify()
    q = sheet(tiles, stamp)
    with Image.frombytes("RGB", SHEET, bytes(q.constBits()), "raw", "RGB", q.bytesPerLine(), 1) as image:
        return export_scan(image, destination)


class CardDialog(QDialog):
    def __init__(self, parent=None, paths=None):
        super().__init__(parent)
        self.setWindowTitle("证件拼页  ·  轻扫")
        self.setAcceptDrops(True)
        self.setMinimumSize(860, 520)
        self.resize(1100, 746)
        self.sides = [None, None]
        self.tiles = [None, None]
        self.index = 0
        self.worker = None
        self.restoring = False
        self.destination = None
        self.timer = QTimer(self, singleShot=True, interval=120)
        self.timer.timeout.connect(self._draw)
        root = column(self, 0)
        header = QFrame(objectName="bar")
        top = row(header, 12)
        top.setContentsMargins(20, 14, 20, 14)
        icon = label("")
        icon.setPixmap(glyph("id", "#087f72", 24).pixmap(24,24))
        top.addWidget(icon)
        top.addWidget(label("证件拼页", "brand"))
        top.addWidget(label("把正反面排在同一张 A4 纸上", "muted"), 1)
        self.swap = button("正反互换", self._swap, tip="交换上下两张照片的位置")
        self.add = button("选择照片", lambda: self._choose(both=True), tip="可同时选两张，按选择结果依次排入正反面")
        self.discard_btn = button("放弃编辑", self.discard, tip="清空两面照片和用途水印")
        top.addWidget(self.discard_btn)
        top.addWidget(self.swap)
        top.addWidget(self.add)
        root.addWidget(header)
        area = row(gap=14)
        area.setContentsMargins(16, 14, 16, 14)
        root.addLayout(area, 1)
        left = QFrame(objectName="panel")
        right = QFrame(objectName="panel")
        area.addWidget(left, 11)
        area.addWidget(right, 9)
        source = column(left, 10)
        source.setContentsMargins(16, 14, 16, 12)
        tabs = row()
        self.tabs = []
        for i, text in enumerate(SIDES):
            b = button(text, lambda _, n=i: self.show_side(n))
            b.setCheckable(True)
            tabs.addWidget(b, 1)
            self.tabs.append(b)
        source.addLayout(tabs)
        self.stack = QStackedWidget()
        self.view = PaperView(editable=True)
        self.layer = DetailLayer(self.view)
        self.view.setMinimumHeight(135)
        self.view.setBackgroundBrush(QColor("#e9eef5"))
        self.view.cornersChanged.connect(self._adjust)
        empty = QFrame(objectName="emptyCard")
        empty.setStyleSheet("#emptyCard { background:#f7faff; border:1px dashed #b8cce6; border-radius:10px; }")
        intro = column(empty, 10)
        intro.addStretch()
        center = Qt.AlignmentFlag.AlignHCenter
        self.upload = button("选择正面照片", self._choose, "accent")
        self.empty_msg = label("", "muted")
        intro.addWidget(self.upload, 0, center)
        intro.addWidget(self.empty_msg, 0, center)
        intro.addStretch()
        self.stack.addWidget(empty)
        self.stack.addWidget(self.view)
        source.addWidget(self.stack, 1)
        self.tip = label("", "hint")
        self.tip.setWordWrap(True)
        source.addWidget(self.tip)
        opts = row()
        self.replace_btn = button("更换", self._choose, tip="重新选择这一面")
        self.rotate_btn = button("旋转 90°", self._rotate)
        self.reset_btn = button("整张图", self._reset)
        self.auto_btn = button("自动找边", self._auto)
        for b in (self.replace_btn, self.rotate_btn, self.reset_btn, self.auto_btn):
            opts.addWidget(b)
        source.addLayout(opts)
        preview = column(right, 10)
        preview.setContentsMargins(16, 14, 16, 12)
        scale = row(gap=5)
        scale.addWidget(label("A4 预览", "title"), 1)
        self.preview = PaperView()
        self.preview.setMinimumHeight(135)
        self.preview.setBackgroundBrush(QColor("#e9eef5"))
        for title, action in (("−", lambda: self.preview.zoom(.8)), ("＋", lambda: self.preview.zoom(1.25)),
                              ("适应", self.preview.fit_image)):
            scale.addWidget(button(title, action, "zoom"))
        preview.addLayout(scale)
        preview.addWidget(self.preview, 1)
        preview.addWidget(label("每面 85.6 × 54 毫米，打印时请选择「实际大小」", "muted"))
        stamp = row()
        self.text = QLineEdit()
        self.text.setPlaceholderText("可选，例如 仅供办理入职使用")
        self.text.setMaxLength(32)
        self.text.setClearButtonEnabled(True)
        self.text.setAccessibleName("用途水印")
        self.text.textChanged.connect(self._schedule)
        stamp.addWidget(label("用途水印"))
        stamp.addWidget(self.text, 1)
        preview.addLayout(stamp)
        footer = QFrame(objectName="bar")
        actions = row(footer, 10)
        actions.setContentsMargins(20, 12, 20, 12)
        self.status = label("", "muted")
        self.status.setWordWrap(True)
        self.status.setMaximumHeight(45)
        self.export = button("导出 A4 副本", self._save, "accent", "另存为 PDF、PNG 或 JPG")
        self.export.setIcon(glyph("export", "#ffffff"))
        self.exit_btn = button("关闭", self.reject)
        actions.addWidget(self.status, 1)
        actions.addWidget(self.exit_btn)
        actions.addWidget(self.export)
        root.addWidget(footer)
        self.panels = [left, right, header, self.exit_btn]
        self.show_side(0)
        self._draw()
        if paths:
            QTimer.singleShot(0, lambda: self.import_paths(paths))

    def discard(self):
        if self.worker or not confirm_discard(self, "两面照片、裁边和水印设置都会清空。"):
            return
        self.timer.stop()
        self.layer.detach()
        for side in self.sides:
            if side:
                side.close()
        self.sides = [None, None]
        self.tiles = [None, None]
        self.destination = None
        self.status.setToolTip("")
        self.text.setText("")
        self.timer.stop()
        self.show_side(0)

    def _choose(self, checked=False, *, both=False):
        if self.worker:
            return
        title = "选择一到两张证件照片" if both else f"选择{SIDES[self.index]}照片"
        mask = PHOTO_FILTER
        if both:
            paths, _ = QFileDialog.getOpenFileNames(self, title, "", mask)
            self.import_paths(paths)
        else:
            filename, _ = QFileDialog.getOpenFileName(self, title, "", mask)
            if filename:
                self.import_paths([filename], self.index)

    def _job(self, task, done, status):
        if self.worker:
            return
        self.timer.stop()
        worker = self.worker = _ScanWorker(task, self)
        for control in self.panels:
            control.setEnabled(False)
        self.export.setEnabled(False)
        self.status.setText(status)

        def finished():
            ok, value = worker.outcome
            worker.outcome = None
            self.worker = None
            worker.deleteLater()
            for control in self.panels:
                control.setEnabled(True)
            if ok:
                done(value)
            else:
                self.show_side(self.index)
                note = str(value) if isinstance(value, (ScanError, OSError)) else "无法处理，请检查照片、目标文件夹和可用内存。"
                self.status.setText("操作未完成，已有照片和文件均保留。")
                QMessageBox.warning(self, "证件拼页未完成", note)
        worker.finished.connect(finished)
        worker.start()

    def import_paths(self, paths, slot=None):
        if self.worker or not paths:
            return
        if len(paths) > 2 or any(Path(name).suffix.lower() not in PHOTO_SUFFIXES for name in paths):
            QMessageBox.information(self, "选择照片", "请添加一张或两张本机 JPG、PNG、HEIC 或 HEIF 照片。")
            return
        if len(paths) == 1 and slot is None:
            slot = self.sides.index(None) if None in self.sides else self.index
        slots = [slot] if len(paths)==1 else [0, 1]

        def read():
            items = []
            try:
                for name in paths:
                    items.append(open_side(name))
                return items
            except Exception:
                for item in items:
                    item.close()
                raise

        def loaded(items):
            for i, item in zip(slots, items):
                if self.sides[i]:
                    self.sides[i].close()
                self.sides[i] = item
                self.tiles[i] = None
            self.show_side(slots[0])
        self._job(read, loaded, "正在读取照片并识别证件四角…")

    def show_side(self, index):
        self.index = index
        self.restoring = True
        active = self.sides[index]
        try:
            for n, b in enumerate(self.tabs):
                b.setChecked(n == index)
                b.setText(SIDES[n] + ("   已添加" if self.sides[n] else "   待添加"))
                b.setToolTip(self.sides[n].file.name if self.sides[n] else f"添加{SIDES[n]}照片")
            self.layer.detach()
            for side in self.sides:
                if side and side is not active:
                    side.release_detail()
            self.view.clear_image()
            self.stack.setCurrentIndex(int(bool(active)))
            self.upload.setText(f"选择{SIDES[index]}照片")
            self.empty_msg.setText(f"或拖入{SIDES[index]}照片" if any(self.sides) else "也可以把正反面两张照片一起拖进来")
            for b in [self.replace_btn, self.auto_btn, self.reset_btn, self.rotate_btn]:
                b.setEnabled(bool(active))
            self.swap.setEnabled(all(self.sides))
            if active:
                self.view.set_image(pil_region(active.pixels, (0, 0, *active.pixels.size)), active.size)
                self.view.set_corners(active.points)
                self._attach(active)
                self.tip.setText("拖动四角对齐证件边缘，Ctrl ＋ 滚轮缩放。" if active.suggested else "未检测到完整边界，请拖动四角框选证件。")
            else:
                self.tip.setText("拍摄时让四个角都入镜，使用与卡片颜色不同的背景。")
        finally:
            self.restoring = False
        self._draw()

    def _attach(self, item):
        self.layer.attach(item.size, item.pixels.width,
                          item.region if item.detail is not None else self._zoom_detail)

    def _zoom_detail(self, box):
        item = self.sides[self.index]
        if item and not self.worker and not item.failed:
            self._load_detail(item)
        return None

    def _load_detail(self, item):
        self.layer.detach()
        # A failed load must not start a new attempt during error recovery.
        item.failed = True
        def loaded(image):
            item.detail = image
            item.failed = False
            active = self.sides[self.index]
            if active is not None:
                self._attach(active)
            self._draw()
        self._job(item.read_detail, loaded, "正在核验并读取原图细节…")

    def _adjust(self, points):
        if self.restoring or self.worker or not self.sides[self.index]:
            return
        self.sides[self.index].points = list(points)
        self.tiles[self.index] = None
        self._schedule()

    def _schedule(self):
        self.export.setEnabled(False)
        self.timer.start()

    def _draw(self):
        self.timer.stop()
        self.discard_btn.setEnabled(any(self.sides) or bool(self.text.text()))
        errors = []
        for i, item in enumerate(self.sides):
            if not item or self.tiles[i] is not None:
                continue
            try:
                if item.detail is None and item.needs_detail():
                    if item.failed:
                        raise ScanError("无法重新读取原图细节，请重新选择照片。")
                    if self.worker is None:
                        self._load_detail(item)
                    return
                self.tiles[i] = item.render()
                if i != self.index:
                    item.release_detail()
            except (ScanError, cv2.error, MemoryError) as exc:
                detail = str(exc) if isinstance(exc, ScanError) else "无法生成这一面，请更换照片。"
                errors.append(SIDES[i] + "  " + detail)
        if self.sides[self.index]:
            self.view.set_valid(self.tiles[self.index] is not None)
        page = sheet(self.tiles, self.text.text().strip(), preview=True)
        if self.preview._fit or not any(self.sides):
            self.preview.set_image(page, SHEET)
        else:
            scale = self.preview.transform().m11()
            center = self.preview.mapToScene(self.preview.viewport().rect().center())
            self.preview.set_image(page, SHEET)
            self.preview.zoom(scale / self.preview.transform().m11())
            self.preview.centerOn(center)
        self.export.setEnabled(all(self.tiles) and self.worker is None)
        if errors:
            self.status.setText(errors[0])
        elif all(self.sides):
            self.status.setText("核对上下顺序、方向和完整边界后再导出。水印只表示用途，不遮盖信息。")
        elif any(self.sides):
            missing = SIDES[self.sides.index(None)]
            self.status.setText(f"还差{missing}照片。点击「{missing}」或直接拖入另一张照片。")
        else:
            self.status.setText("仅在本机处理，关闭窗口后不保留拼页进度。")

    def _swap(self):
        self.sides.reverse()
        self.tiles.reverse()
        self.show_side(1-self.index)

    def _rotate(self):
        self.sides[self.index].turn()
        self.tiles[self.index] = None
        self.show_side(self.index)

    def _reset(self):
        self.view.set_corners(default_corners(*self.sides[self.index].size))

    def _auto(self):
        suggestion = self.sides[self.index].suggested
        if suggestion:
            self.view.set_corners(suggestion)
        else:
            self.tip.setText("未找到可靠边界，已保留当前的四角位置。")

    def _save(self):
        if not self.export.isEnabled():
            return
        default = self.sides[0].file.with_name("证件拼页-A4.pdf")
        name, kind = QFileDialog.getSaveFileName(self, "导出 A4 副本", str(default),
            "PDF (*.pdf);;PNG (*.png);;JPG (*.jpg *.jpeg)", options=QFileDialog.Option.DontConfirmOverwrite)
        if not name:
            return
        target = Path(name)
        suffix = {"PNG": ".png", "JPG": ".jpg"}.get(kind[:3], ".pdf")
        if not (suffix == ".jpg" and target.suffix.lower() == ".jpeg"):
            target = target.with_suffix(suffix)
        self.export_to(target)

    def export_to(self, target):
        if not self.export.isEnabled() or self.worker:
            return
        stamp = self.text.text().strip()
        sides, tiles = tuple(self.sides), tuple(self.tiles)

        def saved(path):
            self.destination = path
            self.show_side(self.index)
            self.status.setText(f"已保存   {path}")
            self.status.setToolTip(str(path))

        self._job(lambda: write_page(sides, tiles, stamp, target), saved, "正在核验原件并保存 A4 副本…")

    def dragEnterEvent(self, event):
        urls = event.mimeData().urls()
        if not self.worker and urls and all(u.isLocalFile() and not u.host() for u in urls):
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()

    def dropEvent(self, event):
        urls = event.mimeData().urls()
        if not self.worker and urls and all(u.isLocalFile() and not u.host() for u in urls):
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
            self.import_paths([u.toLocalFile() for u in urls])

    def done(self, result):
        if self.worker:
            return
        self.timer.stop()
        self.layer.detach()
        for item in self.sides:
            if item:
                item.close()
        self.sides = [None, None]
        self.tiles = [None, None]
        super().done(result)

    def closeEvent(self, event):
        if self.worker:
            event.ignore()
        else:
            super().closeEvent(event)
