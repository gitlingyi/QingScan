"""Shared crop view, page state, Qt worker and scan dialog base."""
from __future__ import annotations

from pathlib import Path
from dataclasses import dataclass, replace

from PIL import Image
from PySide6.QtCore import QPointF, QRectF, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPen, QPolygonF, QTransform
from PySide6.QtWidgets import (
    QApplication, QDialog, QFileDialog, QGraphicsItem, QGraphicsObject,
    QGraphicsScene, QGraphicsView, QListWidgetItem, QMessageBox,
)

from .scanning import (
    CornerDetection, CropFrame, ScanError, ScanPageSpec, default_corners,
    detect_document_corners, validate_corners,
)


def _display_image(image: Image.Image) -> QImage:
    """Bound preview memory while keeping processing in original pixels."""
    scale = min(1.0, 2200 / max(image.size))
    size = tuple(max(1, round(side * scale)) for side in image.size)
    preview = image.resize(size, Image.Resampling.LANCZOS)
    try:
        if preview.mode != "RGB":
            converted = preview.convert("RGB")
            preview.close()
            preview = converted
        data = preview.tobytes()
        return QImage(data, preview.width, preview.height, preview.width * 3,
                      QImage.Format.Format_RGB888).copy()
    finally:
        preview.close()


class _ScanWorker(QThread):
    progress = Signal(str)

    def __init__(self, operation, parent):
        super().__init__(parent)
        self.operation = operation
        self.outcome = None

    def run(self):
        try:
            self.outcome = (True, self.operation())
        except Exception as exc:
            self.outcome = (False, exc)
        finally:
            self.operation = None


class _CornerHandle(QGraphicsObject):
    """A constant-screen-size control in the original image coordinate space."""
    def __init__(self, view, number):
        super().__init__()
        self.view = view
        self.number = number
        self.setFlags(QGraphicsItem.GraphicsItemFlag.ItemIsMovable
                      | QGraphicsItem.GraphicsItemFlag.ItemIgnoresTransformations
                      | QGraphicsItem.GraphicsItemFlag.ItemSendsGeometryChanges
                      | QGraphicsItem.GraphicsItemFlag.ItemIsFocusable)
        self.setZValue(3)
        self.setCursor(Qt.CursorShape.SizeAllCursor)
        self.setToolTip(f"角 {number}：拖到纸张角点；方向键微调，Shift＋方向键移动 10 像素")

    def boundingRect(self):
        return QRectF(-15, -15, 30, 30)

    def paint(self, painter, option, widget=None):
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor("white"), 2))
        painter.setBrush(QColor("#245a91" if self.view.valid else "#b45309"))
        painter.drawEllipse(QPointF(), 12, 12)
        painter.setPen(QColor("white"))
        font = painter.font()
        font.setBold(True)
        font.setPointSize(10)
        painter.setFont(font)
        painter.drawText(QRectF(-12, -12, 24, 24), Qt.AlignmentFlag.AlignCenter, str(self.number))

    def itemChange(self, change, value):
        if change == QGraphicsItem.GraphicsItemChange.ItemPositionChange and self.view.image_size:
            width, height = self.view.image_size
            # Locked rectangles use pixel edges; free perspective uses pixel centres.
            last = 0.0 if getattr(self.view, "aspect", None) else 1.0
            return QPointF(max(0.0, min(width - last, value.x())),
                           max(0.0, min(height - last, value.y())))
        if change == QGraphicsItem.GraphicsItemChange.ItemPositionHasChanged:
            self.view._points_changed()
        return super().itemChange(change, value)

    def keyPressEvent(self, event):
        steps = {Qt.Key.Key_Left: (-1, 0), Qt.Key.Key_Right: (1, 0),
                 Qt.Key.Key_Up: (0, -1), Qt.Key.Key_Down: (0, 1)}
        if event.key() in steps:
            dx, dy = steps[event.key()]
            step = 10 if event.modifiers() & Qt.KeyboardModifier.ShiftModifier else 1
            self.setPos(self.pos() + QPointF(dx * step, dy * step))
            event.accept()
        else:
            super().keyPressEvent(event)


class ScanImageView(QGraphicsView):
    cornersChanged = Signal(object)

    def __init__(self, editable=False, parent=None):
        super().__init__(parent)
        self.setScene(QGraphicsScene(self))
        self.setBackgroundBrush(QColor("#dce1e8"))
        self.setFrameShape(QGraphicsView.Shape.NoFrame)
        self.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorViewCenter)
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setMinimumSize(220, 240)
        self.editable = editable
        self.image_size = None
        self.handles = []
        self.outline = None
        self.valid = True
        self._setting = False
        self._fit = True

    def set_image(self, image: QImage, size):
        from PySide6.QtGui import QPixmap
        self._setting = True
        self.scene().clear()
        self.handles = []
        self.outline = None
        self.image_size = tuple(size)
        item = self.scene().addPixmap(QPixmap.fromImage(image))
        item.setTransformationMode(Qt.TransformationMode.SmoothTransformation)
        item.setTransform(QTransform.fromScale(size[0] / image.width(), size[1] / image.height()))
        item.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        # A small margin keeps the corner controls fully visible after fitting.
        margin = max(size) * 0.035
        self.scene().setSceneRect(QRectF(0, 0, *size).adjusted(-margin, -margin, margin, margin))
        if self.editable:
            self.outline = self.scene().addPolygon(QPolygonF())
            self.outline.setZValue(2)
            self.outline.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
            for number, point in enumerate(default_corners(*size), 1):
                handle = _CornerHandle(self, number)
                self.handles.append(handle)
                self.scene().addItem(handle)
                handle.setPos(QPointF(*point))
        self._setting = False
        self._points_changed()
        self.fit_image()

    def clear_image(self):
        self._setting = True
        self.scene().clear()
        self.handles = []
        self.outline = None
        self.image_size = None
        self._setting = False

    def corners(self):
        return [(handle.pos().x(), handle.pos().y()) for handle in self.handles]

    def set_corners(self, points):
        self._setting = True
        try:
            for handle, point in zip(self.handles, points):
                handle.setPos(QPointF(*point))
        finally:
            self._setting = False
        self._points_changed()

    def _points_changed(self):
        if self._setting or len(self.handles) != 4:
            return
        self.outline.setPolygon(QPolygonF([handle.pos() for handle in self.handles]))
        self.cornersChanged.emit(self.corners())

    def set_valid(self, valid):
        self.valid = valid
        if self.outline:
            pen = QPen(QColor("#245a91" if valid else "#b45309"), 2)
            pen.setCosmetic(True)
            self.outline.setPen(pen)
            self.outline.setBrush(QColor(36, 90, 145, 22) if valid else QColor(180, 83, 9, 30))
        for handle in self.handles:
            handle.update()

    def fit_image(self):
        self._fit = True
        if self.image_size:
            self.fitInView(self.sceneRect(), Qt.AspectRatioMode.KeepAspectRatio)

    def zoom(self, factor):
        if not self.image_size:
            return
        self._fit = False
        current = self.transform().m11()
        target = min(8.0, max(0.01, current * factor))
        self.scale(target / current, target / current)

    def wheelEvent(self, event):
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self.zoom(1.2 if event.angleDelta().y() > 0 else 1 / 1.2)
            event.accept()
        else:
            super().wheelEvent(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self._fit:
            QTimer.singleShot(0, self, lambda: self.fit_image() if self._fit else None)


@dataclass
class _ScanPageState:
    """Only settings and verification state; never retain decoded page pixels."""
    spec: ScanPageSpec
    previewed_spec: ScanPageSpec | None = None
    error: str | None = None
    saved_frame: CropFrame | None = None
    corner_source: str = "full_frame"
    corner_message: str = "当前使用整张图，请对齐纸张四角。"

    @property
    def previewed(self):
        return self.previewed_spec == self.spec and self.error is None


class _PageOperationError(ScanError):
    def __init__(self, errors):
        self.errors = errors
        super().__init__("\n".join(f"第 {index + 1} 页：{message}" for index, message in errors))


class ScannerDialog(QDialog):
    """Ordered photo pages, per-page settings, and bounded-memory PDF export."""
    jobsFinished = Signal()

    def __init__(self, parent=None, initial_path=None):
        super().__init__(parent)
        self.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint, True)
        self.setFont(QFont("Microsoft YaHei UI", 10))
        self.pages = []
        self.current_index = -1
        self.source_path = None
        self.source_image = None
        self.result_image = None
        self.last_export = None
        self.last_error = None
        self._worker = None
        self._busy_button = None
        self._busy_button_text = None
        self._revision = 0
        self._result_revision = None
        self._corners_valid = False
        self._restoring = False
        self._build_ui()
        self._refresh()
        QApplication.instance().aboutToQuit.connect(self._shutdown)
        if initial_path:
            QTimer.singleShot(0, self, lambda: self.load_path(initial_path))

    @property
    def busy(self):
        return self._worker is not None

    @property
    def current_page(self):
        return self.pages[self.current_index] if 0 <= self.current_index < len(self.pages) else None


    def _refresh(self):
        idle = not self.busy
        has_image = self.source_image is not None
        self.open_button.setEnabled(idle)
        self.close_button.setEnabled(idle)
        self.page_list.setEnabled(idle)
        self.move_up_button.setEnabled(idle and self.current_index > 0)
        self.move_down_button.setEnabled(idle and 0 <= self.current_index < len(self.pages) - 1)
        self.remove_button.setEnabled(idle and self.current_page is not None)
        for control in (self.auto_corners_button, self.rotate_button, self.reset_button, self.mode_combo, self.strength_slider, self.source_view):
            control.setEnabled(idle and has_image)
        self.preview_button.setEnabled(idle and has_image and self._corners_valid)
        self.export_button.setEnabled(idle and self.result_image is not None
                                      and self._result_revision == self._revision
                                      and self.current_page is not None and self.current_page.previewed)
        ready = sum(page.previewed for page in self.pages)
        self.batch_export_button.setEnabled(idle and bool(self.pages) and ready == len(self.pages))
        self.batch_label.setText(f"已预览 {ready} / {len(self.pages)} 页\n全部页预览后可合并导出" if self.pages else "尚未添加照片")
        self.progress.setVisible(self.busy)

    def _update_page_list(self):
        self.page_list.blockSignals(True)
        try:
            self.page_list.clear()
            for index, page in enumerate(self.pages):
                status = "源文件错误" if page.error else "已预览" if page.previewed else "待预览"
                item = QListWidgetItem(f"{index + 1} · {page.spec.source_path.name}\n{status}")
                item.setToolTip(str(page.spec.source_path) + "\n" + page.corner_message
                                + ("\n" + page.error if page.error else ""))
                item.setForeground(QColor("#b45309" if page.error else "#1d6b50" if page.previewed else "#172b3a"))
                self.page_list.addItem(item)
            self.page_list.setCurrentRow(self.current_index)
        finally:
            self.page_list.blockSignals(False)

    def _set_busy_button(self, button=None, text=None):
        """Keep the initiating control visibly active while it is click-locked."""
        if self._busy_button is not None:
            previous = self._busy_button
            previous.setText(self._busy_button_text)
            previous.setProperty("scanBusy", False)
            previous.style().unpolish(previous)
            previous.style().polish(previous)
            previous.update()
        self._busy_button = button
        self._busy_button_text = button.text() if button is not None else None
        if button is not None:
            button.setText(text or "正在处理…")
            button.setProperty("scanBusy", True)
            button.style().unpolish(button)
            button.style().polish(button)
            button.update()

    def _start_job(self, operation, finished, status, failed=None, *, busy_button=None, busy_text=None):
        if self.busy:
            return
        self.last_error = None
        worker = _ScanWorker(operation, self)
        worker.progress.connect(self.status_label.setText)
        self._worker = worker
        self._set_busy_button(busy_button, busy_text)
        self.status_label.setText(status)
        self._refresh()

        def done():
            self._worker = None
            self._set_busy_button()
            success, value = worker.outcome
            worker.outcome = None
            try:
                if success:
                    finished(value)
                else:
                    if isinstance(value, _PageOperationError):
                        for index, message in value.errors:
                            if 0 <= index < len(self.pages):
                                self.pages[index].error = message
                                self.pages[index].previewed_spec = None
                        self._update_page_list()
                    if failed:
                        failed(value)
                    self.last_error = str(value) if isinstance(value, (ScanError, OSError)) else "处理未完成，请换一张照片或降低图片尺寸后重试。"
                    self.status_label.setText(self.last_error)
                    QMessageBox.warning(self, "扫描处理未完成", self.last_error)
            finally:
                worker.deleteLater()
                self._refresh()
                self.jobsFinished.emit()
        worker.finished.connect(done)
        worker.start()

    def _progress(self, text):
        self._worker.progress.emit(str(text))


    def load_path(self, path):
        """Replace the batch with one photo."""
        self.load_paths([path])

    def add_paths(self, paths):
        self.load_paths(paths, append=True)


    def _page_changed(self, index):
        if self.busy:
            self.page_list.blockSignals(True)
            self.page_list.setCurrentRow(self.current_index)
            self.page_list.blockSignals(False)
            return
        if index >= 0 and index != self.current_index:
            self.activate_page(index)


    def _restore_active(self, value, page):
        image, display, result, result_display = value
        self.source_image = image
        self.result_image = result
        self._restoring = True
        try:
            self.mode_combo.setCurrentIndex(self.mode_combo.findData(page.spec.mode))
            self.strength_slider.setValue(round(page.spec.strength))
            self.strength_label.setText(str(round(page.spec.strength)))
            self.source_view.set_aspect(page.spec.frame.ratio if page.spec.frame else None)
            self.source_view.set_image(display, image.size)
            self.source_view.set_corners(page.spec.frame.points if page.spec.frame else page.spec.corners)
        finally:
            self._restoring = False
        self._validate_active_corners()
        self.file_label.setText(f"第 {self.current_index + 1} / {len(self.pages)} 页 · {page.spec.source_path.name} · {image.width} × {image.height}")
        if result is not None:
            self._result_revision = self._revision
            self.preview_view.set_image(result_display, result.size)
            self.preview_label.setText(f"{result.width} × {result.height} 像素 · 本页已预览")
        else:
            self._result_revision = None
            self.preview_view.clear_image()
            self.preview_label.setText("本页尚未生成最新预览。")

    def _validate_active_corners(self):
        try:
            validate_corners(self.source_view.corners(), self.source_view.image_size)
            self._corners_valid = True
            hint = self.current_page.corner_message if self.current_page else "四角有效"
            self.corner_label.setText(hint + " · Ctrl＋滚轮缩放")
        except (ScanError, ValueError) as exc:
            self._corners_valid = False
            self.corner_label.setText(str(exc))
        self.source_view.set_valid(self._corners_valid)

    def _corners_changed(self, points):
        if self._restoring or self.busy or self.current_page is None:
            return
        self.current_page.spec = replace(self.current_page.spec, corners=tuple(tuple(point) for point in points))
        self.current_page.corner_source = "manual"
        self.current_page.corner_message = "已手动调整四角，请核对纸张边缘。"
        self._validate_active_corners()
        self._invalidate()

    def _options_changed(self, *args):
        if self._restoring or self.busy or self.current_page is None:
            return
        self.current_page.spec = replace(self.current_page.spec, mode=self.mode_combo.currentData(),
                                         strength=self.strength_slider.value())
        self._invalidate()

    def _strength_changed(self, value):
        self.strength_label.setText(str(value))
        self._options_changed()

    def _invalidate(self, *args):
        self._revision += 1
        self._result_revision = None
        if self.current_page is not None:
            self.current_page.previewed_spec = None
        if self.result_image is not None:
            self.result_image.close()
            self.result_image = None
        if self.preview_view.image_size:
            self.preview_label.setText("预览已过期：请重新生成本页预览后导出。")
        self._update_page_list()
        self._refresh()

    def reset_corners(self):
        if not self.busy and self.source_image is not None:
            self.source_view.set_corners(default_corners(*self.source_image.size))
            self.current_page.corner_source = "full_frame"
            self.current_page.corner_message = "已恢复整张图，可自动识别或手动调整四角。"
            self._validate_active_corners()
            self._update_page_list()

    @staticmethod
    def _detect_suggestion(image):
        """An uncertain or failed detector must never invent crop boundaries."""
        try:
            detection = detect_document_corners(image)
            if detection.corners is not None:
                validate_corners(detection.corners, image.size)
            return detection
        except Exception:
            return CornerDetection(None, "未找到可靠纸张边缘，请手动调整。")


    def move_page(self, offset):
        if self.busy or self.current_page is None:
            return
        target = self.current_index + offset
        if not 0 <= target < len(self.pages):
            return
        self.pages[self.current_index], self.pages[target] = self.pages[target], self.pages[self.current_index]
        self.current_index = target
        self._update_page_list()
        self.file_label.setText(f"第 {target + 1} / {len(self.pages)} 页 · {self.current_page.spec.source_path.name}")
        self._refresh()

    def remove_current_page(self):
        if self.busy or self.current_page is None:
            return
        index = self.current_index
        self._release_images()
        del self.pages[index]
        self.current_index = min(index, len(self.pages) - 1)
        self._update_page_list()
        if self.pages:
            self.activate_page(self.current_index)
        else:
            self.source_path = None
            self._corners_valid = False
            self.file_label.clear()
            self.preview_label.setText("生成后可在这里检查小字、签名和印章。")
            self.status_label.setText("已移除本批全部页面。原始照片未被删除。")
            self._refresh()


    def _choose_export(self):
        if not self.export_button.isEnabled():
            return
        default = self.source_path.with_name(self.source_path.stem + "-scanned.pdf")
        path, selected_filter = QFileDialog.getSaveFileName(self, "导出当前页（保留原件）", str(default),
            "PDF 扫描件 (*.pdf);;PNG 图片 (*.png);;JPG 图片 (*.jpg *.jpeg)",
            options=QFileDialog.Option.DontConfirmOverwrite)
        if not path:
            return
        destination = Path(path)
        suffix = ".png" if selected_filter.startswith("PNG") else ".jpg" if selected_filter.startswith("JPG") else ".pdf"
        accepted = {".jpg", ".jpeg"} if suffix == ".jpg" else {suffix}
        if destination.suffix.lower() not in accepted:
            destination = destination.with_suffix(suffix)
        self.export_to(destination)


    def _choose_batch_export(self):
        if not self.batch_export_button.isEnabled():
            return
        default = self.pages[0].spec.source_path.with_name("扫描件-合并.pdf")
        path, _ = QFileDialog.getSaveFileName(self, "按页面顺序合并导出 PDF", str(default),
                    "PDF 扫描件 (*.pdf)", options=QFileDialog.Option.DontConfirmOverwrite)
        if path:
            destination = Path(path)
            if destination.suffix.lower() != ".pdf":
                destination = destination.with_suffix(".pdf")
            self.export_pdf_to(destination)


    def _release_images(self):
        self.source_view.clear_image()
        self.preview_view.clear_image()
        for name in ("source_image", "result_image"):
            image = getattr(self, name)
            if image is not None:
                image.close()
                setattr(self, name, None)

    def done(self, result):
        if self.busy:
            self.status_label.setText("正在完成当前处理，请稍候再关闭。")
            return
        self._release_images()
        super().done(result)

    def reject(self):
        self.done(QDialog.DialogCode.Rejected)

    def accept(self):
        self.done(QDialog.DialogCode.Accepted)

    def _shutdown(self):
        if self._worker is not None:
            self._worker.wait()

    def closeEvent(self, event):
        if self.busy:
            self.status_label.setText("正在完成当前处理，请稍候再关闭。")
            event.ignore()
        else:
            super().closeEvent(event)
