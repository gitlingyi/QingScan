"""On-device transcription of images and PDFs."""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import io
import json
from pathlib import Path

from PIL import Image
from PySide6.QtCore import Qt, QThread, Signal, QRectF
from PySide6.QtGui import (
    QBrush, QColor, QImage, QKeySequence, QPainter, QPen, QShortcut,
    QTextBlockFormat, QTextBlockUserData, QTextCursor, QTextDocument, QTextFormat, QTextOption,
)
from PySide6.QtWidgets import (
    QApplication, QComboBox, QDialog, QFileDialog, QFrame, QHBoxLayout,
    QMessageBox, QProgressBar, QSizePolicy, QSplitter, QStackedWidget,
    QTextEdit, QVBoxLayout, QWidget,
)

from . import ocr_tiles
from .widgets import Choice, PaperView, label, button as _button, glyph
from qingscan.scanning import ScanError, _local_path
from qingscan.photos import read_photo

MAX_PAGES = 100
MAX_PREVIEWS = 128 * 1024 * 1024
SIDE = 2400
FORMATS = {".png", ".jpg", ".jpeg", ".heic", ".heif", ".pdf"}


def load_ocr():
    """Use only the verified models shipped inside the pinned RapidOCR wheel."""
    import onnxruntime
    import rapidocr
    from rapidocr import RapidOCR
    from rapidocr.utils.typings import EngineType

    directory = Path(rapidocr.__file__).resolve().parent / "models"
    manifest = Path(__file__).with_name("models.json")
    options = {
        "Global.model_root_dir": str(directory),
        "Global.use_det": True, "Global.use_cls": True, "Global.use_rec": True,
        "Global.return_word_box": False, "Global.return_single_char_box": False,
        "Global.text_score": 0.0, "Global.max_side_len": SIDE, "Global.log_level": "critical",
        # Bound CPU use on full-page PDFs. Recognition crops keep the larger resolution.
        "EngineConfig.onnxruntime.intra_op_num_threads": 2,
        "EngineConfig.onnxruntime.inter_op_num_threads": 1,
        "Rec.rec_batch_num": 1, "Cls.cls_batch_num": 1,
        "Det.limit_side_len": 1536, "Det.limit_type": "max",
        "EngineConfig.onnxruntime.use_cuda": False, "EngineConfig.onnxruntime.use_dml": False,
        "EngineConfig.onnxruntime.use_cann": False, "EngineConfig.onnxruntime.use_coreml": False,
    }
    try:
        records = json.loads(manifest.read_text(encoding="utf-8-sig"))
        if len(records) != 3 or {r["stage"] for r in records} != {"Det", "Cls", "Rec"}:
            raise ValueError
        for record in records:
            path = (directory / record["file"]).resolve()
            if (path.parent != directory or path.suffix != ".onnx"
                    or path.stat().st_size != record["bytes"]):
                raise ValueError
            with path.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != record["sha256"]:
                    raise ValueError
            stage = record["stage"]
            options[f"{stage}.engine_type"] = EngineType.ONNXRUNTIME
            options[f"{stage}.model_path"] = str(path)
    except (OSError, ValueError, TypeError, KeyError):
        raise ScanError("本地文字识别模型或配置缺失，或校验未通过。请运行 setup.cmd 修复轻扫环境。") from None
    onnxruntime.disable_telemetry_events()
    return RapidOCR(params=options)


@dataclass
class _Page:
    name: str
    preview: bytes
    lines: list[str]
    boxes: list[QRectF]
    uncertain: int
    document: QTextDocument | None = None
    tiles: int = 1
    boundary: set[int] = field(default_factory=set)


def _lines(result):
    for text, box, score, _ in ocr_tiles.lines(ocr_tiles.detections(result)):
        yield text, box, score


def _recognize(engine, image, name, progress=lambda _: None, cancelled=lambda: False):
    # Large pages are read directly from the original. Only their UI preview
    # is resized, after OCR releases the last model input.
    if cancelled():
        return None
    count = 1
    scale = min(1, SIDE / max(image.size))
    size = tuple(max(1, round(v * scale)) for v in image.size)
    if scale < 1:
        result = ocr_tiles.read_tiles(engine, image, progress, cancelled)
        if result is None:
            return None
        items, count = result
    stream = io.BytesIO()
    with image.resize(size, Image.Resampling.LANCZOS, reducing_gap=2.0) as reduced, reduced.convert("RGB") as rgb:
        if scale == 1:
            items = list(ocr_tiles.detections(engine(rgb)))
        if cancelled():
            return None
        rgb.save(stream, format="JPEG", quality=92, subsampling=0)

    page = _Page(name, stream.getvalue(), [], [], 0, tiles=count)
    sx, sy = size[0] / image.width, size[1] / image.height
    for text, box, score, review in ocr_tiles.lines(items):
        if review:
            page.boundary.add(len(page.lines))
        page.lines.append(text)
        page.boxes.append(QRectF(box.x()*sx, box.y()*sy, box.width()*sx, box.height()*sy))
        page.uncertain += int(score < 0.85 or review)
    return page


class _Reader(QThread):
    progress = Signal(str)
    ready = Signal(object)

    def __init__(self, parent, paths, image, scan_spec=None):
        super().__init__(parent)
        self.paths = paths
        self.image = image if scan_spec is None else None
        self.scan_spec = scan_spec
        self.engine = parent.engine
        self.remaining = MAX_PAGES - len(parent.pages)
        self.budget = MAX_PREVIEWS - sum(len(p.preview) for p in parent.pages)
        self.error = ""
        self.stopped = False
        self.count = 0

    def run(self):
        try:
            if len(self.paths) + int(self.image is not None or self.scan_spec is not None) > self.remaining:
                raise ScanError(f"最多可再添加 {self.remaining} 页，请分批处理。")
            paths = [_local_path(p) for p in self.paths]
            if any(p.suffix.lower() not in FORMATS for p in paths):
                raise ScanError("请添加本机 JPG、JPEG、PNG、HEIC、HEIF 或 PDF 文件。")
            if self.engine is None:
                self.progress.emit("正在加载本机中英文识别模型…")
                self.engine = load_ocr()
            if self.scan_spec is not None and not self.isInterruptionRequested():
                from qingscan.photos import render_scan_page
                self.progress.emit("正在核验原件并按当前设置生成全分辨率扫描页…")
                with render_scan_page(self.scan_spec) as image:
                    self._page(image, "当前扫描页")
            elif self.image is not None and not self.isInterruptionRequested():
                self.progress.emit("正在识别当前扫描页…")
                self._page(self.image, "当前扫描页")
            for index, path in enumerate(paths, 1):
                if self.isInterruptionRequested():
                    break
                label = f"正在识别第 {index} / {len(paths)} 个文件"
                self.progress.emit(label + "…")
                if path.suffix.lower() == ".pdf":
                    self._pdf(path, label)
                else:
                    with read_photo(path)[0] as photo:
                        self._page(photo, path.name)
        except ScanError as exc:
            self.error = str(exc)
        except MemoryError:
            self.error = "内存不足，请缩小图片或分批识别。"
        except Exception as exc:
            self.error = f"未完成识别，请检查文件和本地 OCR 组件（{type(exc).__name__}）。"
        finally:
            self.image = None
            self.scan_spec = None

    def _pdf(self, path, label):
        import pymupdf
        from qingscan.pdf_merge import _open_snapshot, _read_snapshot, PdfMergeError

        try:
            raw, _ = _read_snapshot(path)
            with _open_snapshot(raw, path) as pdf:
                if pdf.page_count > self.remaining:
                    raise ScanError(f"这份 PDF 有 {pdf.page_count} 页，还能添加 {self.remaining} 页，请分批处理。")
                for n, page in enumerate(pdf, 1):
                    if self.isInterruptionRequested():
                        break
                    self.progress.emit(f"{label}   ·   PDF 第 {n} / {pdf.page_count} 页…")
                    # OCR only the visible page, never unverified hidden PDF text.
                    scale = min(4.0, SIDE / max(page.rect.width, page.rect.height))
                    pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), colorspace=pymupdf.csRGB, alpha=False)
                    with Image.frombytes("RGB", (pix.width, pix.height), pix.samples) as photo:
                        self._page(photo, f"{path.name}   ·   第 {n} 页")
        except PdfMergeError as exc:
            raise ScanError(str(exc)) from None

    def _page(self, image, name):
        if self.remaining < 1:
            raise ScanError(f"已达到 {MAX_PAGES} 页上限，请分批识别。")
        result = _recognize(self.engine, image, name,
                            lambda msg: self.progress.emit(f"第 {self.count+1} 页   ·   {msg}"),
                            self.isInterruptionRequested)
        if result is None or self.isInterruptionRequested():
            return
        self.budget -= len(result.preview)
        if self.budget < 0:
            raise ScanError("本批原稿预览占用较大，请分批识别。")
        self.count += 1
        self.remaining -= 1
        self.ready.emit(result)


def _label(text, name="muted"):
    return label(text, name)


class _Line(QTextBlockUserData):
    def __init__(self, rect):
        super().__init__()
        self.rect = rect


class _Original(PaperView):
    """One unobtrusive highlight follows the cursor, even after in-line edits."""
    clicked = Signal(object)

    def __init__(self):
        super().__init__()
        self.setBackgroundBrush(QColor("#e9eff7"))
        self.setAccessibleName("原稿预览")
        self.mark = None
        self.press = None

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.press = event.position().toPoint()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        pos = event.position().toPoint()
        super().mouseReleaseEvent(event)
        if self.press is not None and event.button() == Qt.MouseButton.LeftButton:
            if (pos - self.press).manhattanLength() < QApplication.startDragDistance():
                self.clicked.emit(self.mapToScene(pos))
            self.press = None

    def highlight(self, rect):
        if self.mark is not None:
            self.scene().removeItem(self.mark)
            self.mark = None
        if rect is not None:
            pen = QPen(QColor("#2c6ce7"), 1.3)
            pen.setCosmetic(True)
            self.mark = self.scene().addRect(rect.adjusted(-3, -3, 3, 3), pen, QBrush(QColor(50, 118, 230, 34)))
            self.mark.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
            if not self._fit:
                self.ensureVisible(rect.center().x() - 2, rect.top(), 4, rect.height(), 24, 24)


class _Icon(QWidget):
    def __init__(self):
        super().__init__()
        self.setFixedSize(116, 110)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor("#e8f0ff"))
        p.drawRoundedRect(QRectF(31, 13, 68, 88), 8, 8)
        p.setBrush(QColor("white"))
        p.setPen(QPen(QColor("#96b5ea"), 2))
        p.drawRoundedRect(QRectF(23, 6, 68, 88), 8, 8)
        p.setPen(QPen(QColor("#2664db"), 3, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        for x, dx in ((12, 12), (103, -12)):
            for y, dy in ((23, 11), (78, -11)):
                p.drawLine(x, y, x + dx, y)
                p.drawLine(x, y, x, y + dy)
        for y, w in ((30, 20), (43, 42), (56, 42), (69, 28)):
            p.drawLine(36, y, 36 + w, y)
        p.end()


class RecognitionDialog(QDialog):
    """Read local images or PDFs into editable, page-by-page text."""
    def __init__(self, parent=None, paths=None, image=None, scan_spec=None):
        super().__init__(parent)
        self.setWindowTitle("文字识别  ·  轻扫")
        self.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint, True)
        self.setMinimumSize(900, 550)
        screen = self.screen().availableGeometry()
        self.resize(min(1100, screen.width() - 42), min(740, screen.height() - 70))
        self.setAcceptDrops(True)
        self.engine = None
        self.worker = None
        self.pages = []
        self.last_error = None
        self._build()
        self._refresh()
        QApplication.instance().aboutToQuit.connect(self._shutdown)
        if paths or image is not None or scan_spec is not None:
            self.add_files(paths or [], image, scan_spec)

    @property
    def busy(self):
        return self.worker is not None

    def _build(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        top = QFrame(objectName="bar")
        bar = QHBoxLayout(top)
        bar.setContentsMargins(22, 12, 22, 12)
        bar.setSpacing(12)
        icon = _label("")
        icon.setPixmap(glyph("ocr", size=26).pixmap(26, 26))
        bar.addWidget(icon)
        bar.addWidget(_label("文字识别", "brand"))
        bar.addWidget(_label("中英文  ·  本机离线识别"))
        self.single_name = _label("")
        self.single_name.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.single_name.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        bar.addWidget(self.single_name, 1)
        self.add = _button("＋  添加文件", self._choose, tip="添加本机图片或 PDF   Ctrl+O")
        self.clear = _button("放弃编辑", self._reset, tip="移除所有原稿预览和识别文字，保留原件与已导出的文件")
        self.stop = _button("停止识别", self._cancel)
        for widget in (self.add, self.clear, self.stop):
            bar.addWidget(widget)
        layout.addWidget(top)
        self.progress = QProgressBar()
        self.progress.setFixedHeight(3)
        self.progress.setTextVisible(False)
        self.progress.setRange(0, 0)
        layout.addWidget(self.progress)
        self.stack = QStackedWidget()
        layout.addWidget(self.stack, 1)
        self._intro()
        self._workspace()
        footer = QFrame(objectName="bar")
        bottom = QHBoxLayout(footer)
        bottom.setContentsMargins(22, 12, 22, 12)
        bottom.setSpacing(10)
        self.status = _label("原件保持不变。关闭窗口后不会保留识别记录。")
        self.status.setWordWrap(True)
        self.status.setMaximumHeight(44)
        self.status.setMinimumWidth(0)
        self.status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        bottom.addWidget(self.status, 1)
        self.copy_all = _button("复制全部", lambda: self._copy(True))
        self.save = _button("另存 TXT", self._choose_save, "accent", "保存所有页面文字   Ctrl+S")
        self.save.setIcon(glyph("export", "#ffffff"))
        bottom.addWidget(self.copy_all)
        bottom.addWidget(self.save)
        layout.addWidget(footer)
        self.setStyleSheet("""
            QTextEdit#result { background: #ffffff; color: #19314f; border: 1px solid #dce5f1;
                border-radius: 7px; font-size: 16px; selection-background-color: #225bd8;
                selection-color: white; }
            QTextEdit#result:focus { border-color: #8fb2ef; }
            QLabel#count { color: #225bd8; background: #eaf1ff; font-size: 13px;
                padding: 3px 9px; border-radius: 5px; }
            QComboBox#pages { background: white; padding: 5px 8px; }
            QComboBox#pages::drop-down { border: none; width: 25px; }
            QLabel#hero { font-size: 26px; }
        """)
        for key, fn in (("Ctrl+O", self._choose), ("Ctrl+S", self.save.click),
                        ("Alt+Left", self.previous.click), ("Alt+Right", self.next.click)):
            QShortcut(QKeySequence(key), self, activated=fn)

    def _intro(self):
        empty = QWidget()
        inner = QVBoxLayout(empty)
        inner.setContentsMargins(26, 24, 26, 24)
        self.drop = QFrame(objectName="drop")
        inner.addWidget(self.drop)
        content = QVBoxLayout(self.drop)
        content.setSpacing(12)
        center = Qt.AlignmentFlag.AlignHCenter
        content.addStretch(4)
        content.addWidget(_Icon(), 0, center)
        self.heading = _label("拖入图片或 PDF，提取文字", "hero")
        self.subhead = _label("对照原稿校对，可直接复制文字或另存为 TXT。", "guide")
        content.addWidget(self.heading, 0, center)
        content.addWidget(self.subhead, 0, center)
        content.addSpacing(8)
        self.choose = _button("＋  选择文件", self._choose, "accent", "添加本机文件   Ctrl+O")
        self.choose.setMinimumSize(144, 42)
        content.addWidget(self.choose, 0, center)
        content.addWidget(_label("JPG、JPEG、PNG、HEIC、HEIF、PDF    /    最多 100 页"), 0, center)
        content.addStretch(5)
        self.stack.addWidget(empty)

    def _workspace(self):
        work = QWidget()
        body = QVBoxLayout(work)
        body.setContentsMargins(16, 14, 16, 14)
        body.setSpacing(12)
        self.nav = QWidget()
        nav = QHBoxLayout(self.nav)
        nav.setContentsMargins(0, 0, 0, 0)
        self.previous = _button("上一页", lambda: self.page_list.setCurrentIndex(self.page_list.currentIndex() - 1), tip="Alt+←")
        self.next = _button("下一页", lambda: self.page_list.setCurrentIndex(self.page_list.currentIndex() + 1), tip="Alt+→")
        self.page_list = Choice(objectName="pages")
        self.page_list.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.page_list.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.page_list.setAccessibleName("切换识别页面")
        self.page_list.currentIndexChanged.connect(self._show)
        self.total = _label("")
        nav.addWidget(self.previous)
        nav.addWidget(self.page_list, 1)
        nav.addWidget(self.next)
        nav.addSpacing(5)
        nav.addWidget(self.total)
        body.addWidget(self.nav)

        split = QSplitter(Qt.Orientation.Horizontal)
        split.setChildrenCollapsible(False)
        split.setHandleWidth(12)
        body.addWidget(split, 1)
        source, result = QFrame(objectName="panel"), QFrame(objectName="panel")
        left, right = QVBoxLayout(source), QVBoxLayout(result)
        left_head, right_head = QHBoxLayout(), QHBoxLayout()
        for panel, column, heading in ((source, left, left_head), (result, right, right_head)):
            split.addWidget(panel)
            column.setContentsMargins(14, 10, 14, 12)
            column.setSpacing(9)
            box = QWidget()
            box.setLayout(heading)
            box.setFixedHeight(34)
            heading.setContentsMargins(0, 0, 0, 0)
            heading.setSpacing(7)
            column.addWidget(box)
        split.setSizes([520, 520])
        self.original = _Original()
        self.original.clicked.connect(self._select_line)
        left_head.addWidget(_label("原稿", "title"), 1)
        for caption, action, tip in (("−", lambda: self.original.zoom(0.8), "缩小"),
                                     ("＋", lambda: self.original.zoom(1.25), "放大"),
                                     ("适应", self.original.fit_image, "适应页面")):
            control = _button(caption, action, "zoom", tip)
            control.setAccessibleName(tip)
            left_head.addWidget(control)
        left.addWidget(self.original, 1)
        left.addWidget(_label("Ctrl ＋ 滚轮缩放，拖动查看细节"))
        right_head.addWidget(_label("识别结果", "title"))
        self.count = _label("", "count")
        right_head.addWidget(self.count)
        right_head.addStretch()
        self.copy_page = _button("复制本页", lambda: self._copy(False), "link")
        right_head.addWidget(self.copy_page)
        self.editor = QTextEdit(objectName="result")
        self.editor.setAccessibleName("可编辑的识别结果")
        self.editor.setAcceptRichText(False)
        self.editor.setAcceptDrops(False)
        self.editor.setTabChangesFocus(True)
        self.editor.setPlaceholderText("本页未读到文字，可对照原稿手动输入。")
        self.editor.textChanged.connect(self._changed)
        self.editor.cursorPositionChanged.connect(self._highlight)
        right.addWidget(self.editor, 1)
        self.note = _label("")
        right.addWidget(self.note)
        self.stack.addWidget(work)

    def _choose(self):
        if self.busy:
            return
        files, _ = QFileDialog.getOpenFileNames(self, "添加图片或 PDF", "",
                                                 "图片和 PDF (*.jpg *.jpeg *.png *.heic *.heif *.pdf)")
        if files:
            self.add_files(files)

    def add_files(self, paths, image=None, scan_spec=None):
        if self.busy or (not paths and image is None and scan_spec is None):
            return
        self.last_error = None
        self.start_index = len(self.pages)
        self.worker = _Reader(self, list(paths), image, scan_spec)
        self.worker.progress.connect(self._progress)
        self.worker.ready.connect(self._append)
        self.worker.finished.connect(self._finished)
        self.status.setText("正在准备本地识别…")
        self._refresh()
        self.worker.start()

    def _progress(self, message):
        if self.busy and not self.worker.isInterruptionRequested():
            self.status.setText(message)

    def _append(self, page):
        self.pages.append(page)
        self.page_list.addItem(f"{len(self.pages):02d}    {page.name}")
        self.page_list.setItemData(len(self.pages) - 1, page.name, Qt.ItemDataRole.ToolTipRole)
        if len(self.pages) == self.start_index + 1:
            self.page_list.setCurrentIndex(self.start_index)
        self._refresh()

    def _finished(self):
        worker, self.worker = self.worker, None
        self.engine = worker.engine
        self.last_error = worker.error or None
        if worker.error:
            self.status.setText(f"本次已识别 {worker.count} 页。{worker.error}")
            self.status.setToolTip(self.status.text())
        elif worker.stopped:
            self.status.setText(f"已停止，本次保留 {worker.count} 页。")
        else:
            batch = self.pages[self.start_index:]
            blank = sum(not p.lines for p in batch)
            boundary = sum(len(p.boundary) for p in batch)
            note = f"其中 {blank} 页未读到文字，请检查原稿。" if blank else "请核对姓名、编号和金额。"
            if boundary:
                note += f"有 {boundary} 行跨块或读法不一，请检查橙色标记。"
            self.status.setText(f"本次已识别 {worker.count} 页。{note}")
        worker.deleteLater()
        self._refresh()

    def _cancel(self):
        if self.busy:
            self.worker.stopped = True
            self.worker.requestInterruption()
            self.status.setText("当前步骤结束后停止。保留已完成的页面，未完成的页面不加入结果。")
            self.stop.setEnabled(False)

    def _refresh(self):
        active = bool(self.pages)
        self.stack.setCurrentIndex(int(active))
        self.add.setVisible(active and not self.busy)
        self.clear.setEnabled(active and not self.busy)
        self.stop.setVisible(self.busy)
        self.stop.setEnabled(self.busy and not self.worker.stopped)
        self.progress.setVisible(self.busy)
        self.choose.setEnabled(not self.busy)
        self.choose.setText("正在识别…" if self.busy else "＋  选择文件")
        self.heading.setText("正在提取文字" if self.busy else "拖入图片或 PDF，提取文字")
        self.subhead.setText("第一个页面识别完成后，即可开始校对。" if self.busy else "对照原稿校对，可直接复制文字或另存为 TXT。")
        multiple = len(self.pages) > 1
        self.nav.setVisible(multiple)
        self.copy_all.setVisible(multiple)
        name = self.pages[0].name if len(self.pages) == 1 else ""
        self.single_name.setToolTip(name)
        self.single_name.setText(self.single_name.fontMetrics().elidedText(name, Qt.TextElideMode.ElideMiddle, 340))
        self.save.setVisible(active)
        index = self.page_list.currentIndex()
        self.previous.setEnabled(index > 0)
        self.next.setEnabled(0 <= index < len(self.pages) - 1)
        self.total.setText(f"{index + 1} / {len(self.pages)} 页")
        self._changed()
        self.status.setToolTip(self.status.text())

    def _show(self, index):
        if not 0 <= index < len(self.pages):
            return
        page = self.pages[index]
        self.original.highlight(None)
        image = QImage.fromData(page.preview, "JPEG")
        self.original.set_image(image, image.size().toTuple())
        self.page_list.setToolTip(page.name)
        if page.document is None:
            doc = page.document = QTextDocument(self)
            doc.setDefaultFont(self.editor.font())
            doc.setDocumentMargin(16)
            widths = []
            metrics = self.editor.fontMetrics()
            for line in page.lines:
                for i, field in enumerate(line.split("\t")[:-1]):
                    if i == len(widths):
                        widths.append(0)
                    widths[i] = max(widths[i], min(140, metrics.horizontalAdvance(field) + 22))
            spacing = QTextBlockFormat()
            if widths:
                tabs = []
                position = 0
                for width in widths:
                    position += width
                    tabs.append(QTextOption.Tab(position, QTextOption.TabType.LeftTab))
                spacing.setTabPositions(tabs)
            doc.setPlainText("\n".join(page.lines))
            cursor = QTextCursor(doc)
            cursor.select(QTextCursor.SelectionType.Document)
            spacing.setLineHeight(154, QTextBlockFormat.LineHeightTypes.ProportionalHeight.value)
            cursor.setBlockFormat(spacing)
            for i, rect in enumerate(page.boxes):
                block = doc.findBlockByNumber(i)
                block.setUserData(_Line(rect))
                if i in page.boundary:
                    warning = QTextBlockFormat()
                    warning.setBackground(QColor("#ffebce"))
                    QTextCursor(block).mergeBlockFormat(warning)
            doc.clearUndoRedoStacks()
            doc.setModified(False)
        self.editor.setDocument(page.document)
        note = "点选原稿或文字可相互定位，直接输入即可修改。"
        if not page.lines:
            note = "请检查原稿是否清晰，或直接在上方补充文字。"
        elif page.boundary:
            note = f"橙色标出 {len(page.boundary)} 行，可能有漏字或重复。"
        elif page.uncertain:
            note = f"有 {page.uncertain} 行可能识别有误，请对照原稿校对。"
        elif page.tiles > 1:
            note = f"已识别 {page.tiles} 块。请核对小字和跨列顺序。"
        self.note.setText(note)
        self._highlight()
        self._refresh()

    def _select_line(self, point):
        block = self.editor.document().begin()
        while block.isValid():
            line = block.userData()
            if isinstance(line, _Line) and line.rect.contains(point):
                self.editor.setTextCursor(QTextCursor(block))
                self.editor.ensureCursorVisible()
                self.editor.setFocus()
                return
            block = block.next()

    def _highlight(self):
        cursor = self.editor.textCursor()
        line = cursor.block().userData()
        self.original.highlight(line.rect if isinstance(line, _Line) else None)
        selections = []
        if line and not cursor.hasSelection():
            item = QTextEdit.ExtraSelection()
            marked = cursor.blockFormat().background().color() == QColor("#ffebce")
            item.format.setBackground(QColor("#ffddb1" if marked else "#eaf2ff"))
            item.format.setProperty(QTextFormat.Property.FullWidthSelection, True)
            item.cursor = cursor
            selections.append(item)
        self.editor.setExtraSelections(selections)

    def _changed(self):
        text = self.editor.toPlainText().strip()
        count = sum(map(len, text.splitlines()))
        self.count.setText(f"{count} 字符")
        valid = bool(text)
        self.copy_page.setEnabled(valid)
        any_text = valid or any(bool(self._text(p).strip()) for p in self.pages)
        self.copy_all.setEnabled(not self.busy and any_text)
        self.save.setEnabled(not self.busy and any_text)

    @staticmethod
    def _text(page):
        return page.document.toPlainText() if page.document else "\n".join(page.lines)

    def all_text(self):
        return "\n\n".join(self._text(p) for p in self.pages)

    def _copy(self, whole):
        text = self.all_text() if whole else self.editor.toPlainText()
        if text.strip():
            QApplication.clipboard().setText(text)
            if not self.busy:
                self.status.setText("已复制全部页面文字。" if whole else "已复制本页文字。")

    def _choose_save(self):
        if self.busy or not self.pages:
            return
        path, _ = QFileDialog.getSaveFileName(self, "另存全部文字", "识别文字.txt",
                                              "文本文件 (*.txt)", options=QFileDialog.Option.DontConfirmOverwrite)
        if path:
            try:
                target = self.save_to(path)
            except (OSError, ScanError) as exc:
                message = str(exc) if isinstance(exc, ScanError) else "写入失败，请检查文件夹权限和可用空间。"
                QMessageBox.warning(self, "未保存文字", message)
                return
            self.status.setText(f"已保存 {len(self.pages)} 页文字至 {target.name}")
            self.status.setToolTip(str(target))

    def save_to(self, destination):
        """Exclusively create a UTF-8 file. Never truncate an existing result."""
        if self.busy or not self.all_text().strip():
            raise ScanError("请等待识别完成并确认结果中有文字。")
        target = _local_path(destination)
        if target.suffix.lower() != ".txt":
            target = target.with_name(target.name + ".txt")
        created = False
        try:
            with target.open("x", encoding="utf-8") as stream:
                created = True
                stream.write(self.all_text())
        except FileExistsError:
            raise ScanError("该文件已存在，请换一个文件名，原文件没有改动。") from None
        except OSError:
            if created:
                target.unlink(missing_ok=True)
            raise
        for page in self.pages:
            if page.document:
                page.document.setModified(False)
        return target

    def _discard(self):
        if not any(p.document and p.document.isModified() for p in self.pages):
            return True
        return QMessageBox.question(self, "放弃修改？", "校对后的文字还没有保存。是否放弃修改？",
                                    QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel,
                                    QMessageBox.StandardButton.Cancel) == QMessageBox.StandardButton.Discard

    def _reset(self):
        if self.busy or not self.pages:
            return
        from .widgets import confirm_discard
        if not confirm_discard(self, "将移除本次的全部原稿预览和识别文字，包括尚未保存的校对内容。"):
            return
        self.editor.setExtraSelections([])
        self.editor.setDocument(QTextDocument(self.editor))
        for page in self.pages:
            if page.document:
                page.document.clear()
                page.document.clearUndoRedoStacks()
                page.document.deleteLater()
        self.pages.clear()
        self.start_index = 0
        self.last_error = None
        self.page_list.clear()
        self.page_list.setToolTip("")
        self.note.clear()
        self.original.press = None
        self.original.highlight(None)
        self.original.clear_image()
        self.status.setText("识别记录已清空。可继续添加文件。")
        self._refresh()
        self.choose.setFocus()

    def dragEnterEvent(self, event):
        urls = event.mimeData().urls()
        if not self.busy and urls and all(u.isLocalFile() and not u.host() for u in urls):
            event.acceptProposedAction()
            self.drop.setStyleSheet("QFrame#drop { border-color: #225bd8; background: #f1f6ff; }")

    def dragLeaveEvent(self, event):
        self.drop.setStyleSheet("")
        event.accept()

    def dropEvent(self, event):
        self.drop.setStyleSheet("")
        urls = event.mimeData().urls()
        if not self.busy and urls and all(u.isLocalFile() and not u.host() for u in urls):
            event.acceptProposedAction()
            self.add_files([u.toLocalFile() for u in urls])

    def _shutdown(self):
        if self.busy:
            self.worker.requestInterruption()
            self.worker.wait()

    def done(self, result):
        if self.busy:
            self.status.setText("正在处理，点击「停止识别」后即可关闭。")
        elif self._discard():
            self.engine = None
            super().done(result)

    def closeEvent(self, event):
        if self.busy:
            self.status.setText("正在处理，点击「停止识别」后即可关闭。")
            event.ignore()
        else:
            super().closeEvent(event)
