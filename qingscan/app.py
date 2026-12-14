"""QingScan desktop application."""
from pathlib import Path
import ctypes
import sys

from qingscan import __version__

HERE = Path(__file__).resolve().parent
SAMPLE = HERE / "sample.jpg"



def offline(event, args):
    if event in {"socket.connect", "socket.getaddrinfo", "socket.sendto", "socket.sendmsg"}:
        raise PermissionError("轻扫只在本机处理文件。")


sys.addaudithook(offline)
try:
    from PySide6.QtCore import QLibraryInfo, Qt, QSize, QTimer, QTranslator, QStandardPaths, QPointF, QUrl
    from PySide6.QtGui import (
        QColor, QFont, QIcon, QKeySequence, QPixmap, QShortcut, QDesktopServices,
    )
    from PySide6.QtWidgets import (
        QApplication, QCheckBox, QFileDialog, QFrame,
        QLabel, QListWidget, QMessageBox, QProgressBar, QPushButton, QSlider,
        QSizePolicy, QSplitter, QStackedWidget, QWidget,
    )
    from qingscan.photos import PHOTO_FILTER, PHOTO_SUFFIXES
    from qingscan.session import PhotoSession
    from qingscan.output import A4_LANDSCAPE, A4_PORTRAIT, COMPACT, EQUAL_WIDTH, LOSSLESS, PDF_WIDTH_MM
    from qingscan.detail import ScanDetail
    from qingscan.widgets import Choice, row, column, button, label, PaperView, glyph, confirm_discard
    from qingscan.home import start_page
except (ImportError, OSError):
    ctypes.windll.user32.MessageBoxW(None, "轻扫的运行组件不完整。请关闭窗口，在轻扫目录中运行 setup.cmd 修复环境。", "轻扫无法启动", 0x10)
    raise


class TrialWindow(PhotoSession):
    def _build_ui(self):
        self.setWindowFlags(Qt.WindowType.Window)
        self.setWindowTitle(f"轻扫  ·  独立版  {__version__}")
        self.setAcceptDrops(True)
        self.setMinimumSize(900, 540)
        screen = self.screen().availableGeometry()
        self.resize(min(1340, screen.width() - 48), min(850, screen.height() - 72))
        self.auto_timer = QTimer(self, singleShot=True, interval=460)
        self.auto_timer.timeout.connect(self._auto_preview)
        self._thumbs = {}
        self._masked = set()
        self._home = True
        self._drag_target = None
        outer = column(self, 0)
        header = QFrame(objectName="bar")
        top = row(header, 8)
        top.setContentsMargins(16, 12, 16, 12)
        badge = label("")
        badge.setPixmap(self.windowIcon().pixmap(34, 34))
        top.addWidget(badge)
        top.addWidget(label("轻扫", "brand"))
        self.home_btn = button(" 首页", self._go_home, "link", "返回工具首页，保留当前扫描")
        self.home_btn.setIcon(glyph("back"))
        top.addWidget(self.home_btn)
        self.edition = label("独立版", "muted")
        top.addWidget(self.edition)
        self.file_label = label("", "muted")
        self.file_label.setMinimumWidth(0)
        self.file_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.file_label.setSizePolicy(QSizePolicy.Policy.Ignored,
                                      QSizePolicy.Policy.Preferred)
        top.addWidget(self.file_label, 1)
        self.open_button = button("＋  添加照片", self._choose_photo, "accent", "添加本机照片  Ctrl+O")
        self.close_button = button("放弃编辑", self._reset, tip="清空本批扫描，原件和已导出的文件会保留")
        self.output_title = label("页面尺寸", "muted")
        self.output_size = Choice()
        self.output_size.setAccessibleName("页面尺寸")
        self.output_size.setToolTip("应用于整批。统一宽度保持裁后像素，A4 会按比例缩放并补白。")
        for name, value, tip in (
            ("统一宽度", EQUAL_WIDTH, "PDF 宽 210 毫米，高度随裁后比例变化，不额外补白。"),
            ("A4 竖版", A4_PORTRAIT, "2480 × 3508 像素，等比缩放并居中补白。"),
            ("A4 横版", A4_LANDSCAPE, "3508 × 2480 像素，等比缩放并居中补白。"),
        ):
            self.output_size.addItem(name, value)
            self.output_size.setItemData(self.output_size.count()-1, tip, Qt.ItemDataRole.ToolTipRole)
        self.quality_title = label("输出质量", "muted")
        self.output_quality = Choice()
        self.output_quality.setAccessibleName("输出质量")
        self.output_quality.setToolTip("控制扫描 PDF 的压缩方式。另存图片时，PNG 无损，JPG 有损。")
        self.output_quality.addItem("高清无损", LOSSLESS)
        self.output_quality.addItem("精简压缩", COMPACT)
        self.output_quality.setItemData(0, "无损保存排版后的像素，适合存档。", Qt.ItemDataRole.ToolTipRole)
        self.output_quality.setItemData(1, "彩色和灰度使用 JPEG 压缩，黑白保持无损。", Qt.ItemDataRole.ToolTipRole)
        self.output_title.setBuddy(self.output_size)
        self.quality_title.setBuddy(self.output_quality)
        self.output_size.currentIndexChanged.connect(self.change_size)
        self.output_quality.currentIndexChanged.connect(self.change_quality)
        top.addWidget(self.output_title)
        top.addWidget(self.output_size)
        top.addSpacing(5)
        top.addWidget(self.quality_title)
        top.addWidget(self.output_quality)
        self.resume = button("继续扫描", self._resume, "accent")
        top.addWidget(self.resume)
        self.lock = label("")
        self.lock.setPixmap(glyph("lock", "#168674", 18).pixmap(18, 18))
        self.local = label("离线处理", "muted")
        top.addWidget(self.lock)
        top.addWidget(self.local)
        top.addWidget(self.open_button)
        top.addWidget(self.close_button)
        top.addWidget(button("使用帮助", self._help, "link"))
        outer.addWidget(header)
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(3)
        outer.addWidget(self.progress)
        self.stack = QStackedWidget()
        outer.addWidget(self.stack, 1)
        self.stack.addWidget(start_page(self, SAMPLE))
        self._editor()
        self.bottom = bottom = QFrame(objectName="bar")
        actions = row(bottom, 10)
        actions.setContentsMargins(22, 12, 22, 12)
        self.status_label = label("照片仅在本机处理，原件保持不变。", "muted")
        self.status_label.setWordWrap(True)
        self.status_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.status_label.setMaximumHeight(44)
        self.status_label.setMinimumWidth(0)
        actions.addWidget(self.status_label, 1)
        self.mark_btn = button(" 标注与遮盖", lambda: self.tool("mark", current=True), tip="在本页的扫描结果上遮盖、签名、加水印或批注")
        self.mark_btn.setIcon(glyph("mark"))
        self.ocr_btn = button(" 提取文字", lambda: self.tool("ocr", current=True), tip="直接识别本页扫描结果")
        self.ocr_btn.setIcon(glyph("ocr"))
        for ctrl in (self.ocr_btn, self.mark_btn):
            actions.addWidget(ctrl)
        self.reveal = button("打开文件夹", self._reveal, "link")
        actions.addWidget(self.reveal)
        self.export_button = button("导出本页", self._choose_export, "accent", "另存为 PDF、PNG 或 JPG  Ctrl+S")
        self.batch_export_button = button("合并导出 PDF", self._choose_batch_export, "accent", "逐页预览后按列表顺序合并")
        actions.addWidget(self.export_button)
        actions.addWidget(self.batch_export_button)
        outer.addWidget(bottom)
        for key, action in [("Ctrl+O", self._choose_photo), ("Ctrl+S", self._save_shortcut),
                            ("Ctrl+Return", self.preview_button.click), ("F1", self._help)]:
            QShortcut(QKeySequence(key), self, activated=action)
        if not QApplication.instance().styleSheet():
            QApplication.instance().setStyleSheet((HERE / "style.qss").read_text(encoding="utf-8"))

    def _go_home(self):
        if not self.busy:
            self.auto_timer.stop()
            self._home = True
            self._refresh()

    def _resume(self):
        if self.pages and not self.busy:
            self._home = False
            self._refresh()
            self._schedule()

    def _save_shortcut(self):
        if not self._home:
            self.export_button.click()

    def _reveal(self):
        if self.last_export and not QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.last_export.parent))):
            QMessageBox.information(self, "文件已保存", str(self.last_export))

    def _open_marked_scan(self):
        # Editing uses full output pixels. A fast on-screen preview must never
        # become the source of a flattened or redacted document.
        from qingscan.output import render_output
        spec, size = self.current_page.spec, self.output_mode

        def loaded(full):
            self.status_label.setText("已准备标注页。导出标注副本不会修改当前扫描页。")
            with full:
                self.tool("mark", current=True, rendered=full)
        self._start_job(lambda: render_output(spec, size), loaded, "正在按输出尺寸准备标注页…",
                        busy_button=self.mark_btn, busy_text="准备中…")

    def tool(self, key, paths=None, *, current=False, rendered=None):
        if self.busy or (current and rendered is None and not self.export_button.isEnabled()):
            return
        if current and key == "mark" and rendered is None:
            self._open_marked_scan()
            return
        source = rendered if rendered is not None else self.result_image if current else None
        dialog = None
        self.auto_timer.stop()
        try:
            if key == "ocr":
                from qingscan.recognition import RecognitionDialog
                if current and self.source_image.size != self.source_image.pixels.size:
                    dialog = RecognitionDialog(self, scan_spec=self.current_page.spec)
                else:
                    dialog = RecognitionDialog(self, paths=paths, image=source)
            elif key == "pdf":
                from qingscan.pdf_tool import PdfDialog
                dialog = PdfDialog(self, paths=paths)
            elif key == "id":
                from qingscan.cards import CardDialog
                dialog = CardDialog(self, paths=paths)
            elif key == "mark":
                if paths and len(paths) > 1:
                    QMessageBox.information(self, "请一次打开一份文档", "可打开一张照片或一份多页 PDF。")
                    return
                from qingscan.markup import MarkupDialog
                width_mm = PDF_WIDTH_MM if current and self.output_mode == EQUAL_WIDTH else None
                dialog = MarkupDialog(self, path=paths[0] if paths else None, image=source,
                                      pdf_width_mm=width_mm)
                if current:
                    dialog.scan_exported.connect(self._separate_copy)
            else:
                return
            dialog.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint, True)
            space = self.screen().availableGeometry()
            dialog.resize(min(dialog.width(), space.width() - 24), min(dialog.height(), space.height() - 60))
            dialog.exec()
        except (ValueError, OSError, RuntimeError, ImportError) as exc:
            QMessageBox.warning(self, "暂时无法打开工具", str(exc))
        finally:
            if dialog is not None:
                dialog.deleteLater()
            if not self._home:
                self._schedule()

    def _editor(self):
        editor = QWidget()
        layout = row(editor, 12)
        layout.setContentsMargins(14, 14, 14, 14)
        side = QFrame(objectName="panel")
        sidebar = column(side, 10)
        sidebar.setContentsMargins(10, 14, 10, 12)
        side.setFixedWidth(178)
        sidebar.addWidget(label("页面顺序", "title"))
        self.batch_label = label("", "muted")
        sidebar.addWidget(self.batch_label)
        self.page_list = QListWidget()
        self.page_list.setAccessibleName("扫描页面")
        self.page_list.setIconSize(QSize(36, 50))
        self.page_list.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.page_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.page_list.currentRowChanged.connect(self._page_changed)
        sidebar.addWidget(self.page_list, 1)
        self.next_btn = button("下一张待预览", self._next_page, "link")
        sidebar.addWidget(self.next_btn)
        moves = row()
        self.move_up_button = button("上移", lambda: self.move_page(-1))
        self.move_down_button = button("下移", lambda: self.move_page(1))
        moves.addWidget(self.move_up_button)
        moves.addWidget(self.move_down_button)
        sidebar.addLayout(moves)
        self.remove_button = button("移除本页", self.remove_current_page, tip="仅从列表移除，不删除照片")
        sidebar.addWidget(self.remove_button)
        self.sidebar = side
        layout.addWidget(side)
        split = QSplitter(Qt.Orientation.Horizontal)
        split.setChildrenCollapsible(False)
        split.setHandleWidth(10)
        layout.addWidget(split, 1)
        self.source_view = PaperView(editable=True)
        self.source_view.cornersChanged.connect(self._corners_changed)
        self.preview_view = PaperView()
        self.source_detail = ScanDetail(self.source_view)
        self.preview_detail = ScanDetail(self.preview_view)
        self.corner_label = label("", "hint")
        self.preview_label = label("", "hint")
        for i, (view, hint) in enumerate([(self.source_view, self.corner_label), (self.preview_view, self.preview_label)]):
            panel = QFrame(objectName="panel")
            body = column(panel, 8)
            body.setContentsMargins(12, 12, 12, 10)
            heading = row(gap=6)
            heading.addWidget(label("原图裁边" if i == 0 else "扫描预览", "title"), 1)
            for text, fn in [("−", lambda checked=False, v=view: v.zoom(0.8)),
                             ("＋", lambda checked=False, v=view: v.zoom(1.25)),
                             ("100%", view.native_zoom), ("适应", view.fit_image)]:
                ctrl = button(text, fn, "zoom")
                ctrl.setAccessibleName({"−": "缩小", "＋": "放大", "100%": "原像素查看", "适应": "适应窗口"}[text])
                heading.addWidget(ctrl)
            body.addLayout(heading)
            view.setBackgroundBrush(QColor("#e9eef5"))
            view.setMinimumHeight(155)
            body.addWidget(view, 1)
            hint.setWordWrap(True)
            hint.setFixedHeight(44)
            body.addWidget(hint)
            tools = row(gap=6)
            if not i:
                self.auto_corners_button = button("自动找边", self.detect_corners, tip="识别成功后用自动裁边替换当前四角")
                self.rotate_button = button("旋转 90°", self.rotate_image, tip="顺时针旋转，保留已调好的四角")
                self.reset_button = button("重置", self.reset_corners, tip="将四角恢复到整张图")
                for b in [self.auto_corners_button, self.rotate_button, self.reset_button]:
                    tools.addWidget(b)
                tools.addStretch()
            else:
                self.mode_combo = Choice()
                for text, mode in [("彩色白底", "color"), ("灰度白底", "gray"), ("黑白", "bw")]:
                    self.mode_combo.addItem(text, mode)
                self.mode_combo.currentIndexChanged.connect(self._options_changed)
                self.strength_slider = QSlider(Qt.Orientation.Horizontal)
                self.strength_slider.setRange(0, 100)
                self.strength_slider.setValue(70)
                self.strength_slider.setMinimumWidth(56)
                self.strength_slider.setToolTip("降低强度可保留浅色笔迹。调至 0 可关闭提亮。")
                self.strength_slider.setAccessibleName("提亮强度")
                self.mode_combo.setAccessibleName("扫描模式")
                self.strength_slider.valueChanged.connect(self._strength_changed)
                self.strength_label = label("70")
                self.strength_label.setFixedWidth(28)
                tools.addWidget(self.mode_combo)
                tools.addWidget(label("提亮"))
                tools.addWidget(self.strength_slider, 1)
                tools.addWidget(self.strength_label)
            body.addLayout(tools)
            tail = row()
            if not i:
                tail.addWidget(label("自动内收", "muted"))
                self.inset_combo = Choice()
                self.inset_combo.setAccessibleName("自动找边后每边向内收")
                self.inset_combo.setToolTip("应用于本批自动找边的页面。手动调整和重置过的四角保持原位。")
                self.inset_combo.setFixedWidth(90)
                self.inset_combo.setStyleSheet("QComboBox { min-width: 60px; } QComboBox::drop-down { border: none; width: 23px; }")
                for rate in (0., .003, .005, .01, .015, .02):
                    self.inset_combo.addItem(f"{rate:.1%}" if rate else "关闭", rate)
                self.inset_combo.setCurrentIndex(2)
                self.inset_combo.currentIndexChanged.connect(self.change_inset)
                tail.addWidget(self.inset_combo)
                self.corners_tip = label("拖动圆点调四角", "muted")
                self.corners_tip.setToolTip("按住 1 至 4 号圆点移动。手调后再更改自动内收比例，本页四角会保持原位。")
                tail.addWidget(self.corners_tip)
                tail.addStretch()
            else:
                self.auto_check = QCheckBox("自动预览")
                self.auto_check.setChecked(True)
                self.auto_check.toggled.connect(self._schedule)
                self.preview_button = button("生成预览", self.generate_preview, tip="按当前四角和效果重新生成  Ctrl+Enter")
                tail.addWidget(self.auto_check)
                tail.addStretch()
                tail.addWidget(self.preview_button)
            holder = QWidget()
            holder.setLayout(tail)
            holder.setFixedHeight(36)
            body.addWidget(holder)
            split.addWidget(panel)
        split.setSizes([500, 500])
        self.stack.addWidget(editor)

    @property
    def is_sample(self):
        return len(self.pages) == 1 and self.pages[0].spec.source_path == SAMPLE

    def _refresh(self):
        super()._refresh()
        active = bool(self.pages)
        if not active:
            self._home = True
        editor = active and not self._home
        self.stack.setCurrentIndex(int(editor))
        for widget in (self.open_button, self.home_btn, self.output_title, self.output_size,
                       self.quality_title, self.output_quality):
            widget.setVisible(editor)
        self.edition.setVisible(not editor)
        self.close_button.setVisible(active)
        self.output_size.setEnabled(not self.busy)
        self.output_quality.setEnabled(not self.busy)
        self.inset_combo.setEnabled(not self.busy)
        self.home_btn.setEnabled(not self.busy)
        self.lock.setVisible(not editor)
        self.local.setVisible(not editor)
        self.stack.widget(0).setEnabled(not self.busy)
        self.bottom.setVisible(editor or self.busy)
        self.resume.setVisible(self._home and active)
        self.resume.setEnabled(not self.busy)
        self.resume.setText(f"继续扫描  ·  {len(self.pages)} 页")
        self.choose.setText(" 添加照片" if active and not self.is_sample else " 选择照片")
        self.example.setVisible(not active and self.example.isEnabled())
        self.art.setToolTip("返回当前扫描" if active else "用这张样书交接单试试扫描")
        self.auto_check.setEnabled(not self.busy)
        self.sidebar.setVisible(len(self.pages) > 1)
        self.next_btn.setVisible(any(not page.previewed and not page.error and i != self.current_index
                                     for i, page in enumerate(self.pages)))
        self.next_btn.setEnabled(not self.busy)
        self.batch_export_button.setVisible(editor and len(self.pages) > 1)
        for btn in (self.ocr_btn, self.mark_btn, self.export_button):
            btn.setVisible(editor)
        self.ocr_btn.setEnabled(self.export_button.isEnabled())
        self.mark_btn.setEnabled(self.export_button.isEnabled())
        self.reveal.setVisible(bool(editor and not self.busy and self.last_export and not self.last_error
                                   and self.status_label.text().startswith(("当前页已导出", "已按列表顺序"))))
        if not self.busy:
            self.export_button.setText("导出本页" if len(self.pages) > 1 else "导出扫描件")
            self.export_button.setObjectName("singleExport" if len(self.pages) > 1 else "accent")
            self.export_button.style().unpolish(self.export_button)
            self.export_button.style().polish(self.export_button)
        if active:
            ready = sum(page.previewed for page in self.pages)
            self.batch_label.setText(f"已预览  {ready} / {len(self.pages)} 页")
            if not self.busy:
                self.open_button.setText("换成我的照片" if self.is_sample else "＋  添加照片")
                if self.is_sample:
                    self._show_page_title()
                    self.file_label.setToolTip('合成示例')
                elif self.current_page:
                    f = self.current_page.spec.source_path
                    self.file_label.setToolTip(str(f))
                    self._show_page_title()
                self.preview_button.setText("重新预览" if self.current_page and self.current_page.previewed else "生成预览")
                if self.current_page and self.current_page.previewed and not self.last_error:
                    if self.status_label.text().startswith(("本页预览已生成", "已恢复本页设置")):
                        if self.is_sample:
                            note = "这是合成示例。可直接拖入自己的照片替换它。"
                        elif ready < len(self.pages):
                            note = "点击左侧其他页面逐页预览，全部就绪后即可合并导出。"
                        else:
                            note = "请核对文字、签名和印章。导出的 PDF 为图片，不含可搜索文字。"
                        self.status_label.setText(note)
        else:
            self.file_label.clear()
            self.file_label.setToolTip('')
            self._thumbs.clear()
            self._masked.clear()
            self.corner_label.clear()
            self.preview_label.clear()
            if not self.busy and not self.last_error:
                self.status_label.setText("照片仅在本机处理，原件保持不变。")
        if self.reveal.isVisible() and self.last_export:
            self.status_label.setToolTip(str(self.last_export))
        else:
            self.status_label.setToolTip(self.status_label.text())

    def _show_page_title(self):
        if not self.current_page:
            return
        if self.is_sample:
            self.file_label.setText("示例  ·  样书交接单" if self.width() >= 1060 else "示例")
            return
        title = f"{self.current_index+1}/{len(self.pages)}" if self.width() < 1000 else f"第 {self.current_index+1} / {len(self.pages)} 页"
        if self.width() >= 1100:
            name = self.file_label.fontMetrics().elidedText(self.current_page.spec.source_path.name,
                Qt.TextElideMode.ElideMiddle, max(64, self.width()-1030))
            title += f"   ·   {name}"
        self.file_label.setText(title)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if getattr(self, "pages", None) and not self.busy:
            self._show_page_title()

    def _next_page(self):
        for offset in range(1, len(self.pages)):
            i = (self.current_index + offset) % len(self.pages)
            if not self.pages[i].previewed and not self.pages[i].error:
                self.activate_page(i)
                return

    def _update_page_list(self):
        if self.pages:
            self._home = False
        super()._update_page_list()
        self._thumbs = {id(p): self._thumbs[id(p)] for p in self.pages if id(p) in self._thumbs}
        for i, page in enumerate(self.pages):
            item = self.page_list.item(i)
            state = "请检查原件" if page.error else "已预览" if page.previewed else "待预览"
            title = "示例" if self.is_sample else page.spec.source_path.stem
            title = self.page_list.fontMetrics().elidedText(title, Qt.TextElideMode.ElideMiddle, 77)
            item.setText(f"{i+1}  {title}\n{state}")
            item.setSizeHint(QSize(130, 66))
            if id(page) in self._thumbs:
                item.setIcon(self._thumbs[id(page)])

    def _validate_active_corners(self):
        super()._validate_active_corners()
        manual = self.current_page and self.current_page.corner_source == "manual"
        self.corners_tip.setText("本页已手调" if manual else "拖动圆点调四角")
        if self._corners_valid and self.current_page:
            msg = ("仍可拖动圆点。更改自动内收比例不会移动本页四角。" if manual
                   else self.current_page.corner_message)
            self.corner_label.setText(msg.replace("（建议位置，请核对。）", ""))

    def _restore_active(self, value, page):
        super()._restore_active(value, page)
        thumb = value[1].scaled(80, 110, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        self._thumbs[id(page)] = QIcon(QPixmap.fromImage(thumb))
        if not page.previewed:
            self._schedule()

    def _invalidate(self, *args):
        self.preview_detail.detach()
        super()._invalidate(*args)
        self.preview_view.clear_image()
        self.status_label.setText("已调整本页，请核对更新后的预览。")
        self._schedule()

    def _schedule(self):
        self.auto_timer.stop()
        if self._home or not self.current_page or self.current_page.previewed or self.source_image is None:
            return
        if not self._corners_valid:
            self.preview_label.setText("请先调整左侧四角。")
        elif not self.auto_check.isChecked():
            self.preview_label.setText("点击下方「生成预览」查看效果。")
        else:
            self.preview_label.setText("即将生成预览…")
            self.auto_timer.start()

    def _auto_preview(self):
        if (QApplication.mouseButtons() != Qt.MouseButton.NoButton or self.strength_slider.isSliderDown()
                or QApplication.activeModalWidget() is not None):
            self.auto_timer.start()
        elif self.preview_button.isEnabled() and self.current_page and not self.current_page.previewed:
            self.generate_preview()

    def _start_job(self, *args, **kwargs):
        self.auto_timer.stop()
        super()._start_job(*args, **kwargs)

    def _choose_photo(self):
        if self.busy:
            return
        start = str(self.source_path.parent) if self.source_path and not self.is_sample else ""
        paths, _ = QFileDialog.getOpenFileNames(self, "添加照片", start, PHOTO_FILTER)
        if paths:
            self._import(paths)

    def _import(self, paths):
        if self.busy:
            return
        try:
            self.load_paths(paths, append=not self.is_sample)
        except (OSError, ValueError):
            QMessageBox.warning(self, "无法打开", "请确认照片在本机磁盘上，并且有权限读取。")

    def _separate_copy(self, redacted):
        if redacted:
            self._masked.add(self.current_page.spec.source_digest)
        self.status_label.setText("已另存副本。这里仍是未遮盖的扫描原图，请分享刚才导出的副本。"
                                  if redacted else "已另存标注副本。当前扫描页保持原样。")
        self.reveal.hide()

    def _confirm_original(self, pages):
        if not any(p.spec.source_digest in self._masked for p in pages):
            return True
        answer = QMessageBox.question(self, "此处导出的是未遮盖版本",
            "你已另存过带遮盖的副本。这里导出的扫描件仍会显示原始内容。确定要导出未遮盖的版本吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel)
        return answer == QMessageBox.StandardButton.Yes

    def _choose_batch_export(self):
        if self.batch_export_button.isEnabled() and self._confirm_original(self.pages):
            super()._choose_batch_export()

    def _choose_export(self):
        if not self.export_button.isEnabled() or not self._confirm_original([self.current_page]):
            return
        if not self.is_sample:
            return super()._choose_export()
        folder = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DocumentsLocation)
        name, kind = QFileDialog.getSaveFileName(self, "另存示例扫描件", str(Path(folder) / "样书交接单-示例.pdf"),
                "PDF (*.pdf);;PNG (*.png);;JPG (*.jpg *.jpeg)", options=QFileDialog.Option.DontConfirmOverwrite)
        if name:
            suffix = {"PNG": ".png", "JPG": ".jpg"}.get(kind[:3], ".pdf")
            target = Path(name)
            if not (suffix == ".jpg" and target.suffix.lower() == ".jpeg"):
                target = target.with_suffix(suffix)
            self.export_to(target)

    def _reset(self):
        if self.busy:
            return
        if self.pages and not confirm_discard(self, f"将清空本批 {len(self.pages)} 页照片和所有扫描调整。"):
            return
        self.auto_timer.stop()
        self._release_images()
        self.pages.clear()
        self.current_index = -1
        self.last_export = self.last_error = self.source_path = None
        self._corners_valid = False
        self._result_revision = None
        self._update_page_list()
        self._refresh()

    def _help(self):
        QMessageBox.information(self, "使用轻扫",
            "扫描照片\n拖入 JPG、PNG 或 HEIC / HEIF。自动找边后默认每边内收 0.5%，可调节或关闭。"
            "拖动 1 至 4 号圆点可微调四角。调过的页不受自动内收影响。点「自动找边」重新识别，点「重置」恢复整张图。\n\n"
            "大图查看\nCtrl ＋ 滚轮缩放，点「100%」核对原图细节。标注按原像素位置导出。\n\n"
            "处理文档\n把文件拖到首页的工具上，或点击工具再选文件。直接拖入 PDF 会打开「整理 PDF」。"
            "扫描后还可直接提取本页文字或添加标注。\n\n"
            "保存副本\nCtrl+O 添加照片，Ctrl+Enter 预览，Ctrl+S 单页导出。"
            "多页请逐页预览后合并。\n\n"
            f"页面尺寸与输出质量\n默认「统一宽度」将 PDF 页宽设为 {PDF_WIDTH_MM} 毫米，保留裁后像素，不额外补白。"
            "A4 竖版和横版会等比缩放并补白。PDF 默认「高清无损」，选「精简压缩」可用 JPEG 压缩彩色和灰度页。"
            "黑白页始终无损。另存为图片时，PNG 无损，JPG 有损。\n\n"
            "点击「首页」保留当前扫描。「放弃编辑」清空本批，原件和已导出的文件不会被改写。")

    def _highlight(self, tile=None):
        if self._drag_target is tile:
            return
        for item, marked in [(self._drag_target, False), (tile, True)]:
            if item is not None:
                item.setProperty("dragging", marked)
                item.style().unpolish(item)
                item.style().polish(item)
                item.update()
        self._drag_target = tile

    def _tile(self, event):
        if self._home:
            for tile in self.tiles.values():
                if tile.rect().contains(tile.mapFrom(self, event.position().toPoint())):
                    return tile
        return None

    def dragEnterEvent(self, event):
        urls = event.mimeData().urls()
        if not self.busy and urls and all(u.isLocalFile() and not u.host() for u in urls):
            self.dragMoveEvent(event)

    def dragMoveEvent(self, event):
        event.setDropAction(Qt.DropAction.CopyAction)
        event.accept()
        if self._home:
            self._highlight(self._tile(event) or self.drop)

    def dragLeaveEvent(self, event):
        self._highlight()
        event.accept()

    def dropEvent(self, event):
        self._highlight()
        urls = event.mimeData().urls()
        if self.busy or not urls or not all(u.isLocalFile() and not u.host() for u in urls):
            return
        event.setDropAction(Qt.DropAction.CopyAction)
        event.accept()
        tile = self._tile(event)
        paths = [u.toLocalFile() for u in urls]
        QTimer.singleShot(0, self, lambda: self.open_files(paths, tile.key if tile else None))

    def open_files(self, paths, key=None):
        if not paths or self.busy:
            return
        kinds = {Path(name).suffix.lower() for name in paths}
        photos = PHOTO_SUFFIXES
        if (not kinds <= photos | {".pdf"} or any(str(s).startswith(("//", "\\\\")) for s in paths)):
            QMessageBox.information(self, "未添加文件", "请选择本机磁盘上的 JPG、PNG、HEIC、HEIF 照片或 PDF 文件。")
        elif key == "pdf" and kinds != {".pdf"}:
            QMessageBox.information(self, "请选择 PDF", "若要将照片合成 PDF，请拖到首页的「照片扫描」。")
        elif key == "id" and (not kinds <= photos or len(paths) > 2):
            QMessageBox.information(self, "请添加证件照片", "请拖入一张或两张 JPG、PNG 或 HEIC / HEIF 格式的正反面照片。")
        elif key:
            self.tool(key, paths)
        elif kinds == {".pdf"}:
            self.tool("pdf", paths)
        elif ".pdf" in kinds:
            QMessageBox.information(self, "请分别添加", "扫描和整理时请分开导入照片与 PDF。提取文字可直接拖到「文字识别」。")
        else:
            self._import(paths)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            event.accept()
            return
        super().keyPressEvent(event)

    def done(self, result):
        if not self.busy:
            self.auto_timer.stop()
        super().done(result)


def main():
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("QingScan.Desktop")
    app = QApplication([sys.argv[0]])
    app.setApplicationName("轻扫")
    app.styleHints().setColorScheme(Qt.ColorScheme.Light)
    app.setStyle("Fusion")
    app.setFont(QFont("Microsoft YaHei UI", 10))
    app.setWindowIcon(QIcon(str(HERE / "scan.ico")))
    translator = QTranslator(app)
    if translator.load("qtbase_zh_CN", QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath)):
        app.installTranslator(translator)
    app.setStyleSheet((HERE / 'style.qss').read_text(encoding='utf-8'))
    window = TrialWindow()
    window.show()
    if len(sys.argv) > 1:
        QTimer.singleShot(0, window, lambda: window.open_files(sys.argv[1:]))
    return app.exec()
