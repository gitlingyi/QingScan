"""Local PDF page organizer for QingScan. No OCR or document cache on disk."""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path
import os
import re
import tempfile

import pymupdf
from PySide6.QtCore import Qt, QSize, QTimer, QThread, Signal, QMimeData, QUrl
from PySide6.QtGui import (
    QColor, QDesktopServices, QDrag, QFontMetrics, QKeySequence, QPainter, QPen,
    QPixmap, QShortcut, QTransform,
)
from PySide6.QtWidgets import (
    QApplication, QDialog, QFileDialog, QFrame, QHBoxLayout, QLineEdit,
    QListWidget, QListWidgetItem, QMessageBox,
    QProgressBar, QSizePolicy, QStackedWidget, QStyle, QStyledItemDelegate,
    QVBoxLayout, QWidget,
)

from qingscan.widgets import Choice, PaperView, button as _button, glyph, label
from qingscan.pdf_merge import (
    MAX_BATCH_BYTES, MAX_MERGE_FILES, MAX_MERGE_PAGES, PdfMergeError, PdfMergeSource,
    _local_pdf_path, _open_snapshot, _OutputStream, _read_snapshot, _shift_bookmarks,
)


@dataclass(frozen=True, eq=False)
class _Source:
    # Opening a file twice creates two independent sets of pages.
    ref: PdfMergeSource


@dataclass(frozen=True)
class _Page:
    source: _Source
    index: int
    thumbnail: bytes = field(compare=False, repr=False)
    angle: int = 0


class _Cancelled(Exception):
    pass


def _size(n):
    return f"{n / 1048576:.2f} MB" if n >= 1048576 else f"{max(1, round(n / 1024))} KB"


def _render(page, side):
    longest = max(page.rect.width, page.rect.height)
    if not 0 < longest < 1_000_000:
        raise PdfMergeError("页面尺寸异常，请检查原 PDF。")
    scale = side / longest
    pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), colorspace=pymupdf.csRGB,
                          alpha=False, annots=True)
    return pix.tobytes("jpeg", jpg_quality=88)


def _import(paths, existing, report):
    refs = {p.source: p.source.ref for p in existing}
    if len(refs) + len(paths) > MAX_MERGE_FILES:
        raise PdfMergeError(f"每批最多 {MAX_MERGE_FILES} 份 PDF。")
    total = sum(ref.size_bytes for ref in refs.values())
    added = []
    for i, name in enumerate(paths, 1):
        path = _local_pdf_path(name)
        report(f"读取第 {i} / {len(paths)} 份文件 · {path.name}")
        raw, digest = _read_snapshot(path)
        total += len(raw)
        if total > MAX_BATCH_BYTES:
            raise PdfMergeError("每批文件合计不能超过 1 GiB。")
        with _open_snapshot(raw, path) as doc:
            if doc.xref_get_key(-1, "Encrypt")[0] != "null":
                raise PdfMergeError(f"{path.name} 已加密，请先解锁并另存。")
            if doc.is_repaired:
                raise PdfMergeError(f"{path.name} 结构不完整，请修复后重新添加。")
            if len(existing) + len(added) + len(doc) > MAX_MERGE_PAGES:
                raise PdfMergeError(f"每批最多 {MAX_MERGE_PAGES} 页。")
            source = _Source(PdfMergeSource(path, len(doc), len(raw), digest))
            for j, page in enumerate(doc):
                report(f"生成缩略图 · 文件 {i} / {len(paths)} · 第 {j+1} / {len(doc)} 页", j+1, len(doc))
                added.append(_Page(source, j, _render(page, 340)))
        del raw
    return tuple(added)


def _enlarge(item, report):
    ref = item.source.ref
    report(f"读取 {ref.path.name} · 第 {item.index + 1} 页")
    raw, _ = _read_snapshot(ref.path, ref)
    with _open_snapshot(raw, ref.path) as doc:
        return _render(doc[item.index], 2400)


def _assemble(out, pages, dpi, report):
    # Copy all pages per source first, so page links and form fields retain their
    # relationships. select() then remaps surviving links and removes omitted pages.
    sources = {p.source: [] for p in pages}
    for p in pages:
        sources[p.source].append(p.index)
    order_map = {}
    bookmarks = []
    for n, source in enumerate(sources, 1):
        ref = source.ref
        report(f"核验原件 · 文件 {n} / {len(sources)} · {ref.path.name}")
        raw, _ = _read_snapshot(ref.path, ref)
        with _open_snapshot(raw, ref.path) as original:
            kept = sorted(sources[source])
            if len(kept) < len(original):
                original.select(kept)
            order_map[source] = {index: len(out) + i for i, index in enumerate(kept)}
            bookmarks.extend(_shift_bookmarks(original, len(out)))
            out.insert_pdf(original, links=True, annots=True, widgets=True, join_duplicates=False)
        del raw
    if bookmarks:
        out.set_toc(bookmarks, collapse=0)
    order = [order_map[p.source][p.index] for p in pages]
    if order != list(range(len(out))):
        out.select(order)
    if len(out) != len(pages):
        raise PdfMergeError("页数校验失败，未导出。")
    for i, spec in enumerate(pages):
        if spec.angle:
            page = out[i]
            page.set_rotation((page.rotation + spec.angle) % 360)
    if dpi:
        report(f"压缩彩色和灰度图片至 {dpi} dpi，保留已有文字层…")
        # The "average" sampler only reduces at powers of two. Bicubic
        # downsampling also handles a 180 dpi image targeting 150 dpi.
        api = pymupdf.mupdf
        options = api.PdfImageRewriterOptions()
        for channel in ("color", "gray"):
            for kind in ("lossy", "lossless"):
                prefix = f"{channel}_{kind}_image_"
                setattr(options, prefix + "subsample_method", api.FZ_SUBSAMPLE_BICUBIC)
                setattr(options, prefix + "subsample_threshold", dpi + 1)
                setattr(options, prefix + "subsample_to", dpi)
                setattr(options, prefix + "recompress_method", api.FZ_RECOMPRESS_JPEG)
                setattr(options, prefix + "recompress_quality", "82" if dpi == 150 else "70")
        out.rewrite_images(options=options)


def _save(doc, path):
    with path.open("xb") as stream:
        doc.save(_OutputStream(stream), garbage=4, deflate=True, deflate_fonts=True,
                 deflate_images=True, use_objstms=1)
        stream.flush()
        os.fsync(stream.fileno())
    with pymupdf.open(path) as saved:
        if not saved.is_pdf or saved.is_repaired or saved.needs_pass or len(saved) != len(doc):
            raise PdfMergeError("保存后校验失败，请检查可用空间及 PDF 内容。")
    return path.stat().st_size


def _export(pages, destination, split, dpi, report):
    """Stage on the destination volume. Windows rename publishes without replacing."""
    if not pages:
        raise PdfMergeError("请先选择要导出的页面。")
    if split:
        # Validate the local folder with the same rules as a normal PDF destination.
        path = _local_pdf_path(Path(destination) / "1.pdf", resolve_leaf=False).parent
    else:
        path = _local_pdf_path(destination, resolve_leaf=False)
    if os.path.lexists(path) or path in {p.source.ref.path for p in pages}:
        raise PdfMergeError("目标已存在，请选择新的名称。原件和已有文件未改动。")
    if not path.parent.is_dir():
        raise PdfMergeError("找不到导出目录，请重新选择。")
    # A new, private staging folder allows all split pages to appear together.
    staging = Path(tempfile.mkdtemp(prefix=".qingscan-", dir=path.parent))
    files = []
    size = 0
    try:
        with pymupdf.open() as out:
            _assemble(out, pages, dpi, report)
            if split:
                for n in range(len(pages)):
                    report(f"拆分并校验第 {n+1} / {len(pages)} 页", n+1, len(pages))
                    target = staging / f"第{n+1:0{max(3, len(str(len(pages))))}d}页.pdf"
                    files.append(target)
                    with pymupdf.open() as single:
                        single.insert_pdf(out, from_page=n, to_page=n)
                        size += _save(single, target)
            else:
                report(f"保存并校验 {len(pages)} 页…")
                files.append(staging / "output.pdf")
                size = _save(out, files[0])
        report("正在完成导出…")
        if os.path.lexists(path):
            raise FileExistsError()
        (staging if split else files[0]).rename(path)
        return path, size
    except FileExistsError:
        raise PdfMergeError("导出位置已有同名文件，请换一个名称。") from None
    finally:
        # Never walk a user directory or touch an existing output on failure.
        if staging.is_dir():
            for created in files:
                created.unlink(missing_ok=True)
            staging.rmdir()


def _parse_range(text, length):
    parts = re.split(r"[,，、;；\s]+", re.sub(r"\s*[-–—]\s*", "-", text.strip()))
    result = set()
    for part in parts:
        match = re.fullmatch(r"(\d{1,5})(?:-(\d{1,5}))?", part)
        if not match:
            raise PdfMergeError("请按 1, 3-5 的格式输入页码。")
        first, last = int(match[1]), int(match[2] or match[1])
        if not 1 <= first <= last <= length:
            raise PdfMergeError(f"请输入 1 至 {length} 之间的页码，范围请从小到大填写。")
        result.update(range(first - 1, last))
    return sorted(result)


class _Job(QThread):
    progress = Signal(str, int, int)

    def __init__(self, parent, operation):
        super().__init__(parent)
        self.operation = operation
        self.value = self.error = None

    def report(self, text, current=0, total=0):
        if self.isInterruptionRequested():
            raise _Cancelled
        if not total or current in (1, total) or current % max(1, total // 100) == 0:
            self.progress.emit(text, current, total)

    def run(self):
        try:
            self.value = self.operation(self.report)
        except _Cancelled:
            self.error = ""
        except PdfMergeError as exc:
            self.error = str(exc)
        except MemoryError:
            self.error = "可用内存不足，请减少文件或页面数量。"
        except OSError:
            self.error = "文件读写失败，请检查路径长度、文件夹权限与磁盘空间。"
        except Exception:
            self.error = "无法处理这份 PDF，请检查文档是否损坏，或选择保真模式重试。"
        finally:
            self.operation = None


def _label(text, name="muted"):
    return label(text, name)


def _row(*widgets, gap=8):
    layout = QHBoxLayout()
    layout.setSpacing(gap)
    for widget in widgets:
        if widget is None:
            layout.addStretch(1)
        else:
            layout.addWidget(widget)
    return layout


def _vertical(card, margin=16, spacing=10):
    box = QVBoxLayout(card)
    box.setContentsMargins(margin, margin, margin, margin)
    box.setSpacing(spacing)
    return box


def _pixmap(data, angle):
    pix = QPixmap()
    if not pix.loadFromData(data):
        raise PdfMergeError("无法显示页面，请检查图像组件。")
    return pix.transformed(QTransform().rotate(angle)) if angle else pix


class _Tiles(QStyledItemDelegate):
    def sizeHint(self, option, index):
        return self.parent().gridSize()

    def paint(self, painter, option, index):
        grid = self.parent()
        item = grid.pages[index.row()]
        selected = option.state & QStyle.StateFlag.State_Selected
        hover = option.state & QStyle.StateFlag.State_MouseOver
        painter.save()
        painter.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform)
        rect = option.rect.adjusted(5, 5, -5, -5)
        blue = QColor("#225bd8")
        painter.setBrush(QColor("#eaf2ff" if selected else "#eef3fa" if hover else "#f5f7fb"))
        painter.setPen(QPen(blue, 1.5) if selected else Qt.PenStyle.NoPen)
        painter.drawRoundedRect(rect, 8, 8)
        key = (id(item.thumbnail), item.angle)
        if key not in grid.cache:
            if len(grid.cache) >= 48:
                grid.cache.pop(next(iter(grid.cache)))
            grid.cache[key] = _pixmap(item.thumbnail, item.angle)
        page = grid.cache[key]
        area = rect.adjusted(11, 12, -11, -55)
        size = page.size().scaled(area.size(), Qt.AspectRatioMode.KeepAspectRatio)
        center = area.center()
        area.setSize(size)
        area.moveCenter(center)
        painter.fillRect(area.adjusted(-1, -1, 1, 2), QColor("#d4dfed"))
        painter.drawPixmap(area, page)
        if selected:
            x, y = rect.left()+7, rect.top()+7
            painter.setBrush(blue)
            painter.setPen(QPen(QColor("white"), 1))
            painter.drawEllipse(x, y, 21, 21)
            painter.setPen(QPen(QColor("white"), 2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            painter.drawLine(x+5, y+11, x+9, y+15)
            painter.drawLine(x+9, y+15, x+16, y+7)
        font = option.font
        font.setBold(True)
        font.setPixelSize(14)
        painter.setFont(font)
        painter.setPen(blue if selected else QColor("#19314f"))
        label = f"第 {index.row()+1} 页" + (f"   {item.angle}°" if item.angle else "")
        painter.drawText(rect.adjusted(0, rect.height()-50, 0, -26), Qt.AlignmentFlag.AlignCenter, label)
        font.setBold(False)
        font.setPixelSize(12)
        painter.setFont(font)
        painter.setPen(QColor("#526882"))
        metrics = QFontMetrics(font)
        suffix = f" · {item.index+1}"
        stem = metrics.elidedText(item.source.ref.path.stem, Qt.TextElideMode.ElideMiddle,
                                  rect.width()-18-metrics.horizontalAdvance(suffix))
        painter.drawText(rect.adjusted(0, rect.height()-29, 0, -7), Qt.AlignmentFlag.AlignCenter, stem+suffix)
        painter.restore()


class _Grid(QListWidget):
    moved = Signal(int)
    removeRequested = Signal()
    pages = ()

    def __init__(self):
        super().__init__()
        self.cache = {}
        self.setViewMode(self.ViewMode.IconMode)
        self.setResizeMode(self.ResizeMode.Adjust)
        self.setMovement(self.Movement.Static)
        self.setSelectionMode(self.SelectionMode.ExtendedSelection)
        self.setVerticalScrollMode(self.ScrollMode.ScrollPerPixel)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setMouseTracking(True)
        self.setItemDelegate(_Tiles(self))
        self.setDragDropMode(self.DragDropMode.InternalMove)
        self.setDropIndicatorShown(False)
        self.marker = QFrame(self.viewport())
        self.marker.setStyleSheet("background: #225bd8; border-radius: 1px;")
        self.marker.hide()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        width = self.width() - 22  # Reserve the scrollbar even before layout.
        self.setGridSize(QSize(max(126, width // max(1, width // 170)), 226))

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Delete:
            if not event.isAutoRepeat():
                self.removeRequested.emit()
            event.accept()
        else:
            super().keyPressEvent(event)

    def startDrag(self, actions):
        if not self.selectedIndexes():
            return
        drag = QDrag(self)
        data = QMimeData()
        data.setData("application/x-qingscan-page", b"move")
        drag.setMimeData(data)
        drag.setPixmap(self.viewport().grab(self.visualRect(self.selectedIndexes()[0])).scaledToWidth(80))
        drag.exec(Qt.DropAction.MoveAction)
        self.marker.hide()

    def dragEnterEvent(self, event):
        if event.source() is self:
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event):
        if event.source() is not self:
            event.ignore()
            return
        pos = event.position().toPoint()
        idx = self.indexAt(pos)
        rect = self.visualRect(idx) if idx.isValid() else self.visualItemRect(self.item(self.count()-1))
        after = not idx.isValid() or pos.x() >= rect.center().x()
        self.insert_at = idx.row() + int(after) if idx.isValid() else self.count()
        self.marker.setGeometry(rect.right()-1 if after else rect.left(), rect.y()+6, 3, rect.height()-12)
        self.marker.show()
        event.acceptProposedAction()

    def dropEvent(self, event):
        if event.source() is self and hasattr(self, "insert_at"):
            self.marker.hide()
            self.moved.emit(self.insert_at)
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragLeaveEvent(self, event):
        self.marker.hide()
        super().dragLeaveEvent(event)


class PdfDialog(QDialog):
    """Organize and export local files. All mutations are in-memory until export."""
    pages = ()
    busy = False
    last_export = last_error = None

    def __init__(self, parent=None, paths=None):
        super().__init__(parent)
        self.setWindowTitle("整理 PDF  ·  轻扫")
        self.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint, True)
        self.setAcceptDrops(True)
        self.setMinimumSize(900, 550)
        screen = self.screen().availableGeometry()
        self.resize(min(1100, screen.width()-48), min(740, screen.height()-72))
        self.history = []
        self.saved = ()
        self.worker = None
        self._build()
        self._show_pages([])
        QApplication.instance().aboutToQuit.connect(self._shutdown)
        if paths:
            QTimer.singleShot(0, self, lambda: self.add_paths(paths))

    def _build(self):
        outer = _vertical(self, 0, 0)
        bar = QFrame(objectName="bar")
        header = _vertical(bar, 13)
        self.summary = _label("")
        self.add = _button("＋  添加 PDF", self._choose, "accent", "从本机选择一份或多份 PDF   Ctrl+O")
        self.undo = _button("撤销", self._undo, tip="撤销上一步操作   Ctrl+Z")
        self.discard = _button("放弃编辑", self._reset, tip="移除本次整理的全部页面和撤销记录，保留原件与已导出的文件")
        self.close_btn = _button("关闭", self.reject, "link")
        icon = _label("")
        icon.setPixmap(glyph("pdf", "#ce533d", 24).pixmap(24, 24))
        top = _row(icon, _label("整理 PDF", "brand"), self.summary, None,
                   self.add, self.undo, self.discard, self.close_btn, gap=12)
        top.setContentsMargins(8, 0, 8, 0)
        header.addLayout(top)
        outer.addWidget(bar)
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(3)
        self.progress.hide()
        outer.addWidget(self.progress)

        self.stack = QStackedWidget()
        body = QHBoxLayout()
        body.setContentsMargins(18, 16, 18, 16)
        body.addWidget(self.stack)
        outer.addLayout(body, 1)
        blank = QFrame(objectName="drop")
        bl = _vertical(blank, 18, 14)
        center = Qt.AlignmentFlag.AlignHCenter
        bl.addStretch()
        mark = _label("", "pdfMark")
        mark.setPixmap(glyph("pdf", "#ce533d", 48).pixmap(48, 48))
        mark.setAlignment(Qt.AlignmentFlag.AlignCenter)
        mark.setFixedSize(84, 84)
        bl.addWidget(mark, 0, center)
        bl.addWidget(_label("把 PDF 拖到这里", "hero"), 0, center)
        bl.addWidget(_label("可以一次添加多份，按页合并、拆分、旋转或压缩。", "guide"), 0, center)
        bl.addSpacing(6)
        self.start = _button(" 选择本机 PDF", self._choose, "accent")
        self.start.setIcon(glyph("folder", "#ffffff"))
        self.start.setFixedSize(168, 44)
        bl.addWidget(self.start, 0, center)
        bl.addWidget(_label("原件保持不变，整理后另存新文件。"), 0, center)
        bl.addStretch()
        self.stack.addWidget(blank)

        editor = QWidget()
        self.stack.addWidget(editor)
        middle = QHBoxLayout(editor)
        middle.setContentsMargins(0, 0, 0, 0)
        middle.setSpacing(14)
        left = QFrame(objectName="panel")
        middle.addWidget(left, 1)
        layout = _vertical(left, 12, 8)
        self.count = _label("", "title")
        self.choose_all = _button("全选", self._toggle_all, "link")
        self.ranges = QLineEdit(objectName="pdfRange")
        self.ranges.setPlaceholderText("页码，如 1, 3-5")
        self.ranges.setFixedWidth(148)
        self.ranges.returnPressed.connect(self._select_range)
        pick = _button("选中", self._select_range, tip="按照当前排列的页码选择")
        layout.addLayout(_row(self.count, self.choose_all, None, self.ranges, pick))
        self.grid = _Grid()
        self.grid.setAccessibleName("PDF 页面缩略图")
        self.grid.itemSelectionChanged.connect(self._refresh)
        self.grid.itemDoubleClicked.connect(lambda item: self._preview(self.grid.row(item)))
        self.grid.moved.connect(self._drop_pages)
        layout.addWidget(self.grid, 1)
        layout.addWidget(_label("拖动调整顺序，双击放大查看。按住 Ctrl 多选，Shift 连选。"))

        right = QFrame(objectName="panel")
        right.setFixedWidth(246)
        middle.addWidget(right)
        controls = _vertical(right, 15, 8)
        controls.addWidget(_label("编辑所选页", "title"))
        self.previous = _button("前移", lambda: self._step(-1))
        self.next = _button("后移", lambda: self._step(1))
        self.left = _button("左转 90°", lambda: self._rotate(-90))
        self.right = _button("右转 90°", lambda: self._rotate(90))
        self.remove = _button("移除所选页", self._remove, "removePages", "只从当前列表移除，可以撤销")
        controls.addLayout(_row(self.previous, self.next))
        controls.addLayout(_row(self.left, self.right))
        controls.addWidget(self.remove)
        controls.addStretch()
        divider = QFrame(objectName="pdfRule")
        divider.setFixedHeight(1)
        controls.addWidget(divider)
        controls.addWidget(_label("导出设置", "title"))
        self.scope = Choice()
        self.scope.setAccessibleName("导出范围")
        self.scope.addItems(["全部页面", "仅选中页"])
        self.scope.currentIndexChanged.connect(self._refresh)
        controls.addWidget(self.scope)
        self.quality = Choice()
        self.quality.setAccessibleName("PDF 压缩方式")
        self.quality.addItems(["保真 · 无损优化", "压缩图片 · 150 dpi", "压缩图片 · 96 dpi"])
        self.quality.currentIndexChanged.connect(self._refresh)
        controls.addWidget(self.quality)
        self.note = _label("")
        self.note.setWordWrap(True)
        self.note.setFixedHeight(43)
        controls.addWidget(self.note)
        self.export = _button("另存为 PDF", lambda: self._choose_output(False), "accent", "按当前顺序另存为一份 PDF   Ctrl+S")
        self.export.setIcon(glyph("export", "#ffffff"))
        self.split = _button("按页拆分", lambda: self._choose_output(True), tip="在新文件夹中，每页保存一份 PDF")
        controls.addWidget(self.export)
        controls.addWidget(self.split)

        footer = QFrame(objectName="bar")
        self.status = _label("仅在本机处理。支持未加密的 PDF，最多 100 份、5,000 页。")
        self.status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.folder = _button("打开导出文件夹", self._open_folder, "link")
        self.folder.hide()
        self.cancel = _button("取消操作", self._cancel)
        self.cancel.hide()
        info = _button("使用说明", self._help, "link")
        strip = _row(self.status, self.folder, self.cancel, info)
        strip.setStretch(0, 1)
        strip.setContentsMargins(20, 6, 14, 6)
        footer.setLayout(strip)
        outer.addWidget(footer)
        self.setStyleSheet("""
            QLabel#pdfMark { background:#fff1ec; border-radius:18px; }
            QComboBox::drop-down { border: none; width: 25px; }
            QLineEdit#pdfRange { border:1px solid #c7d3e2; border-radius:6px; padding:6px 9px; min-height:20px; background:white; }
            QLineEdit#pdfRange:focus { border-color:#225bd8; }
            QFrame#pdfRule { background:#dde5f0; }
            QPushButton#removePages:enabled { color:#b44041; }
            QPushButton#removePages:hover:enabled { border-color:#df9f9f; background:#fff3f3; }
        """)
        for key, callback in (("Ctrl+O", self.add.click), ("Ctrl+Z", self.undo.click), ("Ctrl+S", self.export.click)):
            QShortcut(QKeySequence(key), self, activated=callback)
        self.grid.removeRequested.connect(self.remove.click)

    def _set_status(self, text):
        self.status.setToolTip(text)
        self.status.setText(self.status.fontMetrics().elidedText(
            text, Qt.TextElideMode.ElideMiddle, max(420, self.width()-360)))

    def _progress(self, text, current, total):
        self._set_status(text)
        self.progress.setRange(0, total)
        self.progress.setValue(current)

    def _task(self, operation, finish):
        if self.busy:
            return
        self.busy = True
        self.last_error = None
        self.progress.setRange(0, 0)
        self._refresh()
        worker = self.worker = _Job(self, operation)
        worker.progress.connect(self._progress)

        def done():
            self.busy = False
            self.worker = None
            self.last_error = worker.error
            worker.deleteLater()
            self._refresh()
            if self.last_error is not None:
                self._set_status(self.last_error or "已取消，文件和页面保持不变。")
                if self.last_error:
                    QMessageBox.warning(self, "未完成操作", self.last_error)
                return
            self._set_status("已就绪。")
            finish(worker.value)
            worker.value = None

        worker.finished.connect(done)
        worker.start()

    def _cancel(self):
        if self.worker:
            self.worker.requestInterruption()
            self.cancel.setEnabled(False)
            self._set_status("当前步骤结束后取消…")

    def _selected(self):
        return sorted(index.row() for index in self.grid.selectedIndexes())

    def _refresh(self, *_):
        idle = not self.busy
        n = len(self.pages)
        indices = self._selected()
        k = len(indices)
        self.cancel.setVisible(not idle)
        self.cancel.setEnabled(not idle)
        self.progress.setVisible(not idle)
        self.stack.setEnabled(idle)
        self.add.setEnabled(idle)
        self.close_btn.setEnabled(idle)
        self.undo.setEnabled(idle and bool(self.history))
        self.discard.setEnabled(idle and bool(self.pages or self.history))
        self.count.setText(f"已选 {k} / {n} 页")
        self.choose_all.setText("取消全选" if k == n else "全选")
        self.previous.setEnabled(k > 0 and indices[-1] >= k)
        self.next.setEnabled(k > 0 and indices[0] < n-k)
        for button in (self.left, self.right, self.remove):
            button.setEnabled(k > 0)
        self.scope.setItemText(0, f"全部页面   ·   {n} 页")
        self.scope.setItemText(1, f"仅选中页   ·   {k} 页")
        count = k if self.scope.currentIndex() else n
        self.export.setEnabled(count > 0)
        self.split.setEnabled(count > 1)
        self.export.setText("选页另存为 PDF" if self.scope.currentIndex()
                            else "合并为 PDF" if self.file_count > 1 else "另存为 PDF")
        self.split.setText(f"按页拆分为 {count} 份" if count > 1 else "按页拆分")
        if self.quality.currentIndex():
            self.note.setText("有损压缩，保留已有文字层。细字和印章可能变模糊。")
            self.note.setStyleSheet("color:#995016")
        else:
            self.note.setText("保留图像精度和已有文字层。文件大小可能不会减小。")
            self.note.setStyleSheet("")

    def _select(self, indices):
        self.grid.blockSignals(True)
        try:
            self.grid.clearSelection()
            if indices:
                self.grid.setCurrentRow(indices[0])
                for i in indices:
                    self.grid.item(i).setSelected(True)
                self.grid.scrollToItem(self.grid.item(indices[0]))
        finally:
            self.grid.blockSignals(False)
        self._refresh()

    def _show_pages(self, indices):
        sources = set(item.source for item in self.pages)
        self.file_count = len(sources)
        size = sum(s.ref.size_bytes for s in sources)
        self.summary.setText(f"{len(sources)} 份原件   ·   {_size(size)}   ·   {len(self.pages)} 页" if sources
                             else "合并、拆分与压缩")
        self.stack.setCurrentIndex(int(bool(self.pages)))
        self.grid.blockSignals(True)
        try:
            self.grid.clear()
            self.grid.cache.clear()
            self.grid.pages = self.pages
            for n, item in enumerate(self.pages, 1):
                name = item.source.ref.path
                tile = QListWidgetItem(f"第 {n} 页 · {name.name} · 原第 {item.index+1} 页")
                tile.setToolTip(f"{name}\n原文件第 {item.index+1} 页，双击放大查看")
                self.grid.addItem(tile)
        finally:
            self.grid.blockSignals(False)
        self.ranges.clear()
        self._select(indices)

    def _toggle_all(self):
        if len(self._selected()) == len(self.pages):
            self.grid.clearSelection()
        else:
            self.grid.selectAll()

    def _select_range(self):
        try:
            indices = _parse_range(self.ranges.text(), len(self.pages))
        except PdfMergeError as exc:
            self._set_status(str(exc))
            self.ranges.selectAll()
            return
        self._select(indices)
        self.scope.setCurrentIndex(1)
        self._set_status("已按页码选择，导出范围已切换为「仅选中页」。")
        self.grid.setFocus()

    def _remember(self):
        self.history.append((self.pages, self._selected()))
        self.history = self.history[-25:]

    def _undo(self):
        if not self.busy and self.history:
            self.pages, selection = self.history.pop()
            self._show_pages(selection)
            self._set_status("已撤销上一步。")

    def _reset(self):
        if self.busy or not (self.pages or self.history):
            return
        from qingscan.widgets import confirm_discard
        if not confirm_discard(self, "将移除本次整理的全部页面，清空撤销记录并恢复默认导出设置。"):
            return
        self.pages = self.saved = ()
        self.history.clear()
        self.last_export = self.last_error = None
        self.folder.hide()
        self.folder.setToolTip("")
        self.grid.marker.hide()
        self.ranges.setText("")
        self.scope.setCurrentIndex(0)
        self.quality.setCurrentIndex(0)
        self._show_pages([])
        self._set_status("已放弃本次整理，可继续添加 PDF。")
        self.start.setFocus()

    def _commit(self, pages, indices, message):
        if self.busy or tuple(pages) == self.pages:
            return
        self._remember()
        self.pages = tuple(pages)
        self._show_pages(indices)
        self._set_status(message + "   ·   Ctrl+Z 撤销")

    def _rotate(self, angle):
        indices = self._selected()
        pages = list(self.pages)
        for i in indices:
            pages[i] = replace(pages[i], angle=(pages[i].angle+angle) % 360)
        self._commit(pages, indices, f"已旋转 {len(indices)} 页。")

    def _remove(self):
        indices = set(self._selected())
        if not indices:
            return
        rest = [p for i, p in enumerate(self.pages) if i not in indices]
        self._commit(rest, [], f"已从列表移除 {len(indices)} 页，原件未改动。")
        self.scope.setCurrentIndex(0)

    def _step(self, direction):
        pages = list(self.pages)
        selected = set(self._selected())
        for i in sorted(selected, reverse=direction > 0):
            j = i + direction
            if 0 <= j < len(pages) and j not in selected:
                pages[i], pages[j] = pages[j], pages[i]
                selected.remove(i)
                selected.add(j)
        self._commit(pages, sorted(selected), "已调整页面顺序。")

    def _drop_pages(self, position):
        indices = self._selected()
        chosen = [self.pages[i] for i in indices]
        excluded = set(indices)
        rest = [p for i, p in enumerate(self.pages) if i not in excluded]
        at = position - sum(i < position for i in indices)
        rest[at:at] = chosen
        self._commit(rest, list(range(at, at+len(indices))), "已调整页面顺序。")

    def _choose(self):
        paths, _ = QFileDialog.getOpenFileNames(self, "添加一份或多份本机 PDF", "", "PDF (*.pdf)")
        self.add_paths(paths)

    def add_paths(self, paths):
        if self.busy or not paths:
            return
        existing = self.pages

        def added(items):
            if existing:
                self._remember()
            self.pages = existing + items
            if not existing:
                self.saved = self.pages
                self.history.clear()
            self.scope.setCurrentIndex(0)
            self._show_pages([len(existing)])
            self._set_status(f"已添加 {len(items)} 页。另存会生成新文件，数字签名可能失效，附件可能丢失。")

        self._task(lambda report: _import(tuple(paths), existing, report), added)

    def _choose_output(self, split):
        if self.busy or not self.pages:
            return
        pages = tuple(self.pages[i] for i in self._selected()) if self.scope.currentIndex() else self.pages
        if not pages or split and len(pages) < 2:
            return
        file = pages[0].source.ref.path
        dpi = (0, 150, 96)[self.quality.currentIndex()]
        if dpi:
            reply = QMessageBox.question(
                self, "确认有损压缩", f"将降低高分辨率图片的清晰度，保留已有文字层。"
                f"小字或印章可能变模糊，压缩后的文件也可能更大。\n\n继续以 {dpi} dpi 导出 {len(pages)} 页？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
            if reply != QMessageBox.StandardButton.Yes:
                return
        if split:
            name = file.stem[:70] + "-拆分"
            directory = QFileDialog.getExistingDirectory(
                self, f"选择保存位置，将新建「{name}」并保存 {len(pages)} 份 PDF", str(file.parent))
            if not directory:
                return
            target = Path(directory) / name
            n = 2
            while os.path.lexists(target):
                target = Path(directory) / f"{name}-{n}"
                n += 1
        else:
            tag = "选页" if len(pages) != len(self.pages) else "合并" if self.file_count > 1 else "整理"
            path = file.parent / (file.stem[:80] + "-" + tag + ("-压缩" if dpi else "") + ".pdf")
            name, _ = QFileDialog.getSaveFileName(
                self, f"另存 {len(pages)} 页为一份 PDF", str(path), "PDF (*.pdf)",
                options=QFileDialog.Option.DontConfirmOverwrite)
            if not name:
                return
            target = Path(name if name.lower().endswith(".pdf") else name + ".pdf")

        def complete(result):
            self.last_export, size = result
            if pages == self.pages:
                self.saved = self.pages
            self.folder.setToolTip(str(self.last_export))
            self.folder.show()
            label = f"已拆分 {len(pages)} 份" if split else f"已保存 {len(pages)} 页"
            self._set_status(f"{label}   ·   {_size(size)}   ·   {self.last_export}")

        self._task(lambda report: _export(pages, target, split, dpi, report), complete)

    def _open_folder(self):
        target = self.last_export
        if target is None:
            return
        folder = target if target.is_dir() else target.parent
        if not folder.is_dir() or not QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder))):
            self._set_status("无法打开文件夹，请检查导出文件是否已移动。")

    def _preview(self, index):
        if not 0 <= index < len(self.pages) or self.busy:
            return
        item = self.pages[index]

        def show(data):
            window = QDialog(self)
            window.setWindowTitle(f"第 {index+1} 页  ·  {item.source.ref.path.name}")
            window.resize(self.width()-100, self.height()-45)
            body = _vertical(window, 10)
            view = PaperView()
            image = _pixmap(data, item.angle).toImage()
            view.set_image(image, (image.width(), image.height()))
            view.setBackgroundBrush(QColor("#e9eff7"))
            body.addWidget(view, 1)
            body.addLayout(_row(_label("Ctrl 加滚轮缩放，拖动画面查看细节。"), None,
                                _button("缩小", lambda: view.zoom(0.8)), _button("适应", view.fit_image),
                                _button("放大", lambda: view.zoom(1.25)), _button("关闭", window.accept, "accent")))
            QTimer.singleShot(0, view.fit_image)
            window.exec()
            window.deleteLater()

        self._task(lambda report: _enlarge(item, report), show)

    def _help(self):
        QMessageBox.information(self, "整理 PDF",
            "添加一份或多份本机 PDF。每份最大 256 MiB，每批最多 100 份、5,000 页，合计不超过 1 GiB。"
            "请先解锁加密文件。\n\n"
            "拖动缩略图调整顺序，Ctrl 多选、Shift 连选，或输入 1, 3-5 并点击「选中」。"
            "页码以当前排列为准。双击缩略图查看细节。Ctrl+Z 可撤销最近 25 步。\n\n"
            "选择「全部页面」可合并所有文件，选择「仅选中页」可提取页面。按页拆分会在所选目录内新建文件夹。"
            "无损优化保留原图精度。有损压缩降低图片分辨率，不会给扫描页添加文字。\n\n"
            "原件保持不变。数字签名、附件、目录、链接和复杂表单可能无法完整保留。"
            "此工具不用于脱敏，分享前请自行检查。")

    def dragEnterEvent(self, event):
        urls = event.mimeData().urls()
        if not self.busy and urls and all(u.isLocalFile() and not u.host() for u in urls):
            event.acceptProposedAction()

    def dropEvent(self, event):
        urls = event.mimeData().urls()
        if not self.busy and urls and all(u.isLocalFile() and not u.host() for u in urls):
            event.acceptProposedAction()
            self.add_paths([u.toLocalFile() for u in urls])

    def _shutdown(self):
        if self.worker:
            self.worker.requestInterruption()
            self.worker.wait()

    def done(self, result):
        if self.busy:
            self._set_status("正在处理，请等待完成或点击「取消操作」。")
            return
        if self.pages and self.pages != self.saved:
            choice = QMessageBox.question(
                self, "关闭整理窗口", "尚未完整导出当前排列。关闭后将丢失本次整理进度，原件不变。仍要关闭？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
            if choice != QMessageBox.StandardButton.Yes:
                return
        self.grid.cache.clear()
        super().done(result)
