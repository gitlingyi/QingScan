"""Progressive native-resolution tiles over a bounded Qt preview."""
import math

from PySide6.QtCore import QEvent, QObject, QTimer, Qt, QRectF
from PySide6.QtGui import QImage, QPixmap, QTransform
from PySide6.QtWidgets import QGraphicsPixmapItem
from shiboken6 import isValid


def pil_region(image, box):
    """Copy only a requested PIL rectangle. No pixel memory crosses image lifetimes."""
    with image.crop(box) as patch:
        if patch.mode != "RGB":
            with patch.convert("RGB") as rgb:
                data = rgb.tobytes()
        else:
            data = patch.tobytes()
        return QImage(data, patch.width, patch.height, patch.width * 3,
                      QImage.Format.Format_RGB888).copy()


class DetailLayer(QObject):
    """Use original image coordinates for all tiles; crop handles remain on top."""
    EDGE = 1024

    def __init__(self, view):
        super().__init__(view)
        self.view = view
        self.items = {}
        self.pending = []
        self.fetch = self.previous = None
        self.idle = QTimer(self, singleShot=True, interval=64)
        self.idle.timeout.connect(self._plan)
        self.step = QTimer(self, singleShot=True, interval=1)
        self.step.timeout.connect(self._next)
        view.viewport().installEventFilter(self)

    def detach(self):
        self.step.stop()
        self.idle.stop()
        self.pending.clear()
        self.fetch = self.previous = None
        self._prune(set())

    def attach(self, size, proxy_width, region_callback):
        self.detach()
        if proxy_width < size[0]:
            self.size = size
            self.threshold = proxy_width / size[0]
            self.fetch = region_callback
            self.view.viewport().update()

    def eventFilter(self, obj, event):
        if self.fetch is not None and event.type() == QEvent.Type.Paint:
            transform = self.view.viewportTransform()
            state = (transform.m11(), transform.dx(), transform.dy(),
                     obj.width(), obj.height(), self.view.devicePixelRatioF())
            if self.previous != state:
                self.previous = state
                self.step.stop()
                self.pending.clear()
                self.idle.start()
        return False

    def _prune(self, keep):
        for key in list(self.items):
            if key not in keep:
                item = self.items.pop(key)
                if isValid(item) and item.scene():
                    item.scene().removeItem(item)

    def _plan(self):
        if not self.fetch or not self.view.isVisible():
            return
        zoom = self.view.transform().m11() * self.view.devicePixelRatioF()
        if zoom <= self.threshold * 1.02:
            self._prune(set())
            return
        region = self.view.mapToScene(self.view.viewport().rect()).boundingRect()
        region = region.intersected(QRectF(0, 0, *self.size))
        # Decimate the resident tiles by powers of two, never below the screen resolution.
        divisor = 1
        while zoom * divisor <= .5:
            divisor *= 2
        edge = self.EDGE
        keys = {(x, y, divisor)
                for y in range(math.floor(region.top()/edge)*edge, math.ceil(region.bottom()), edge)
                for x in range(math.floor(region.left()/edge)*edge, math.ceil(region.right()), edge)}
        self._prune(keys)
        cx, cy = region.center().toTuple()
        self.pending = sorted(keys - self.items.keys(),
                              key=lambda k: (k[0]+edge/2-cx)**2+(k[1]+edge/2-cy)**2, reverse=True)
        self._next()

    def _next(self):
        if not self.pending or not self.fetch or not self.view.isVisible():
            return
        key = self.pending.pop()
        x, y, div = key
        w, h = min(self.EDGE, self.size[0]-x), min(self.EDGE, self.size[1]-y)
        try:
            pixels = self.fetch((x, y, x+w, y+h))
            if pixels is None or pixels.isNull():
                return
            if div > 1:
                pixels = pixels.scaled(max(1, round(w/div)), max(1, round(h/div)),
                                       Qt.AspectRatioMode.IgnoreAspectRatio,
                                       Qt.TransformationMode.SmoothTransformation)
            item = QGraphicsPixmapItem(QPixmap.fromImage(pixels))
            item.setShapeMode(QGraphicsPixmapItem.ShapeMode.BoundingRectShape)
            item.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
            item.setTransformationMode(Qt.TransformationMode.SmoothTransformation)
            item.setTransform(QTransform.fromScale(w / pixels.width(), h / pixels.height()))
            item.setPos(x, y)
            item.setZValue(1)
            self.view.scene().addItem(item)
            self.items[key] = item
        except (OSError, MemoryError, ValueError, RuntimeError):
            # Keep the composited overview visible even if a detail could not be read.
            self.pending.clear()
            return
        if self.pending:
            self.step.start()


class ScanDetail(DetailLayer):
    """Reload a verified original on demand without blocking the photo editor."""
    def __init__(self, view):
        super().__init__(view)
        from PySide6.QtWidgets import QApplication
        self.loader = self.full = self.worker = None
        self.revision = 0
        QApplication.instance().aboutToQuit.connect(self.shutdown)

    def detach(self):
        self.revision += 1
        self.loader = None
        self._release()
        super().detach()

    def _release(self):
        if self.full is not None:
            self.full.close()
            self.full = None

    def shutdown(self):
        self.detach()
        if self.worker:
            self.worker.wait()

    def connect_photo(self, size, proxy_width, *, pixels=None, loader=None):
        if pixels is not None:
            self.attach(size, proxy_width, lambda box: pil_region(pixels, box))
        else:
            self.attach(size, proxy_width, self._tile)
            self.loader = loader

    def _plan(self):
        if self.view.transform().m11() * self.view.devicePixelRatioF() <= getattr(self, "threshold", 0) * 1.02:
            self._release()
        super()._plan()

    def _tile(self, box):
        if self.full is not None:
            return pil_region(self.full, box)
        if self.worker is not None or not self.loader:
            return None
        from workspace_core.scanner_ui import _ScanWorker
        revision = self.revision
        worker = self.worker = _ScanWorker(self.loader, self)

        def loaded():
            self.worker = None
            success, image = worker.outcome
            worker.outcome = None
            worker.deleteLater()
            if revision != self.revision:
                if success:
                    image.close()
                if self.fetch:
                    self.idle.start()
                return
            if success and image.size == self.size:
                self.full = image
                self._plan()
            else:
                if success:
                    image.close()
                self.loader = None
                from PySide6.QtWidgets import QToolTip
                QToolTip.showText(self.view.mapToGlobal(self.view.rect().center()),
                                  "原图未能重新加载，当前显示的是预览。请检查原件。", self.view)
        worker.finished.connect(loaded)
        worker.start()
        return None
