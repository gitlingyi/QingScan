"""Movable, fixed-aspect crop frame atop the existing free-perspective editor."""
import math

from PySide6.QtCore import Qt, QPointF, QRectF
from PySide6.QtGui import QColor, QCursor, QPainter, QPainterPath, QPen

from .scanning import MIN_EDGE
from .widgets import PaperView


class FrameView(PaperView):
    """Rectangles use pixel boundaries [0, width] × [0, height] in scene space."""

    def __init__(self, editable=True, parent=None):
        super().__init__(editable, parent)
        self.aspect = None
        self._shade = self._drag = self._selected = None
        self._tips = []
        self._tracking = self.hasMouseTracking()

    def set_aspect(self, ratio: float | None):
        """Switch tools without changing coordinates or emitting cornersChanged."""
        if ratio is not None and (ratio <= 0 or not math.isfinite(ratio)):
            raise ValueError("取景框宽高比必须为正数。")
        if self.aspect == ratio:
            return
        self.aspect = ratio
        self._drag = self._selected = None
        self.scene().clearFocus()
        mode = self.DragMode
        self.setDragMode(mode.ScrollHandDrag if ratio is None else mode.NoDrag)
        self.setMouseTracking(self._tracking or ratio is not None)
        self._style_handles()
        self._update_shade()
        self.set_valid(self.valid)
        self.viewport().setCursor(Qt.CursorShape.OpenHandCursor)

    def set_image(self, image, size):
        self._shade = self._drag = self._selected = None
        super().set_image(image, size)
        self._tips = [h.toolTip() for h in self.handles]
        self._style_handles()

    def clear_image(self):
        self._shade = self._drag = self._selected = None
        self._tips.clear()
        super().clear_image()

    def _style_handles(self):
        for i, (handle, tip) in enumerate(zip(self.handles, self._tips)):
            if self.aspect is None:
                handle.setCursor(Qt.CursorShape.SizeAllCursor)
                handle.setToolTip(tip)
            else:
                handle.setCursor(self._cursor(i))
                handle.setToolTip("拖动此角等比缩放，对角不动。方向键微调，Shift 加速。")

    def set_valid(self, valid):
        super().set_valid(valid)
        if self.aspect is not None and self.outline:
            self.outline.setBrush(Qt.BrushStyle.NoBrush)

    def _points_changed(self):
        if not self._setting and len(self.handles) == 4:
            self._update_shade()
        super()._points_changed()

    def _update_shade(self):
        if self.aspect is None or len(self.handles) != 4:
            if self._shade is not None:
                self.scene().removeItem(self._shade)
                self._shade = None
            return
        path = QPainterPath()
        path.addRect(QRectF(0, 0, *self.image_size))
        path.addRect(QRectF(self.handles[0].pos(), self.handles[2].pos()))
        if self._shade is None:
            # Above the native image tiles, below the outline and numbered grips.
            self._shade = self.scene().addPath(path, QPen(Qt.PenStyle.NoPen), QColor(7, 19, 39, 105))
            self._shade.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
            self._shade.setZValue(1.5)
        else:
            self._shade.setPath(path)

    def _hit(self, position, modifiers):
        if modifiers & Qt.KeyboardModifier.AltModifier:
            return "pan"
        matrix = self.viewportTransform()
        points = [matrix.map(h.pos()) for h in self.handles]
        box = QRectF(points[0], points[2])
        # Preserve a draggable centre even when the four grips overlap at fit zoom.
        if box.adjusted(box.width()/4, box.height()/4, -box.width()/4, -box.height()/4).contains(position):
            return "move"
        distance, index = min((math.hypot(p.x()-position.x(), p.y()-position.y()), i)
                              for i, p in enumerate(points))
        if distance <= 15:
            return index
        return "move" if box.contains(position) else "pan"

    @staticmethod
    def _cursor(target):
        if target == "pan":
            return Qt.CursorShape.OpenHandCursor
        if target == "move":
            return Qt.CursorShape.SizeAllCursor
        return Qt.CursorShape.SizeFDiagCursor if target in (0, 2) else Qt.CursorShape.SizeBDiagCursor

    def _change(self, target, points, dx, dy, *, keyboard=False):
        """Compute every point from the initial gesture to avoid cumulative drift."""
        width, height = self.image_size
        (l, t), _, (r, b), _ = points
        if dx == 0 and dy == 0:
            if points != self.corners():
                self.set_corners(points)
            return
        if target == "move":
            dx = min(width - r, max(-l, dx))
            dy = min(height - b, max(-t, dy))
            l, t, r, b = l+dx, t+dy, r+dx, b+dy
        else:
            ax, ay = points[(target + 2) % 4]
            sx = -1 if target in (0, 3) else 1
            sy = -1 if target in (0, 1) else 1
            ratio = self.aspect
            if keyboard:
                # Exactly one source pixel on the pressed axis, ten with Shift.
                change = sx * dx / ratio + sy * dy
            else:
                # Project the pointer delta onto the frame's diagonal.
                change = (sx * dx * ratio + sy * dy) / (ratio * ratio + 1)
            minimum = max(MIN_EDGE, MIN_EDGE / ratio)
            maximum = min((ax if sx < 0 else width-ax) / ratio, ay if sy < 0 else height-ay)
            h = min(maximum, max(minimum, b-t+change))
            x = min(width, max(0., ax + sx * h * ratio))
            y = min(height, max(0., ay + sy * h))
            l, r = sorted((ax, x))
            t, b = sorted((ay, y))
        result = [(l, t), (r, t), (r, b), (l, b)]
        if result != self.corners():
            self.set_corners(result)

    def mousePressEvent(self, event):
        if self.aspect is None or len(self.handles) != 4 or event.button() != Qt.MouseButton.LeftButton:
            return super().mousePressEvent(event)
        self.setFocus(Qt.FocusReason.MouseFocusReason)
        target = self._hit(event.position(), event.modifiers())
        self._selected = target if isinstance(target, int) else None
        self._drag = (target, event.position(), self.corners(),
                      self.horizontalScrollBar().value(), self.verticalScrollBar().value())
        self.viewport().setCursor(Qt.CursorShape.ClosedHandCursor if target == "pan" else self._cursor(target))
        self.viewport().update()
        event.accept()

    def mouseDoubleClickEvent(self, event):
        if self.aspect is None:
            return super().mouseDoubleClickEvent(event)
        self.mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self.aspect is None or len(self.handles) != 4:
            return super().mouseMoveEvent(event)
        if self._drag:
            target, start, points, x, y = self._drag
            delta = event.position() - start
            if target == "pan":
                self.horizontalScrollBar().setValue(x - round(delta.x()))
                self.verticalScrollBar().setValue(y - round(delta.y()))
            else:
                scale = self.transform().m11()
                self._change(target, points, delta.x()/scale, delta.y()/scale)
        else:
            self.viewport().setCursor(self._cursor(self._hit(event.position(), event.modifiers())))
        event.accept()

    def mouseReleaseEvent(self, event):
        if not self._drag or event.button() != Qt.MouseButton.LeftButton:
            return super().mouseReleaseEvent(event)
        self.mouseMoveEvent(event)
        self._drag = None
        self.viewport().setCursor(self._cursor(self._hit(event.position(), event.modifiers())))
        event.accept()

    def keyPressEvent(self, event):
        if self.aspect is not None and len(self.handles) == 4:
            steps = {Qt.Key.Key_Left: (-1, 0), Qt.Key.Key_Right: (1, 0),
                     Qt.Key.Key_Up: (0, -1), Qt.Key.Key_Down: (0, 1)}
            if event.key() in steps and not self._drag:
                dx, dy = steps[event.key()]
                step = 10 if event.modifiers() & Qt.KeyboardModifier.ShiftModifier else 1
                target = "move" if self._selected is None else self._selected
                self._change(target, self.corners(), dx*step, dy*step, keyboard=True)
                event.accept()
                return
            if event.key() == Qt.Key.Key_Alt and not self._drag:
                self.viewport().setCursor(Qt.CursorShape.OpenHandCursor)
        super().keyPressEvent(event)

    def keyReleaseEvent(self, event):
        if (self.aspect is not None and len(self.handles) == 4
                and event.key() == Qt.Key.Key_Alt and not self._drag):
            position = QPointF(self.viewport().mapFromGlobal(QCursor.pos()))
            self.viewport().setCursor(self._cursor(self._hit(position, event.modifiers())))
        super().keyReleaseEvent(event)

    def focusOutEvent(self, event):
        self._drag = self._selected = None
        super().focusOutEvent(event)

    def drawForeground(self, painter, rect):
        super().drawForeground(painter, rect)
        if self._selected is not None and len(self.handles) == 4:
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            pen = QPen(QColor("#3479dd"), 2)
            pen.setCosmetic(True)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            radius = 16 / self.transform().m11()
            painter.drawEllipse(self.handles[self._selected].pos(), radius, radius)
            painter.restore()
