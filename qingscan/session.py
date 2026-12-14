"""Scan session: keep crop coordinates on original pixels, display bounded previews."""
from dataclasses import dataclass, replace
from hashlib import file_digest
import math
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from PySide6.QtCore import Qt

from qingscan.scanner_ui import ScannerDialog, _PageOperationError, _ScanPageState, _display_image
from qingscan.scanning import (
    MAX_FILE_BYTES, MAX_SCAN_PAGES, CropFrame, ScanError, ScanPageSpec, default_corners,
    _check_size, _local_path, scan_image, validate_corners,
)
from qingscan.photos import read_photo, load_scan_page
from qingscan.output import export_page, export_pages, fit_page, render_output


def dimensions(corners):
    a, b, c, d = corners
    return _check_size((round(max(math.dist(a,b), math.dist(c,d)))+1,
                        round(max(math.dist(b,c), math.dist(d,a)))+1))


def inset(corners, size, fraction):
    """Inset in rectified paper space. Never guess a missing boundary."""
    original = tuple(tuple(p) for p in corners)
    if not fraction:
        return original
    (a,b,c,d), (width,height) = original, size
    left = 0. if max(a[0], d[0]) <= 0.5 else fraction
    right = 1. if min(b[0], c[0]) >= width-1.5 else 1.-fraction
    top = 0. if max(a[1], b[1]) <= 0.5 else fraction
    bottom = 1. if min(c[1], d[1]) >= height-1.5 else 1.-fraction
    unit = np.float32([(0,0), (1,0), (1,1), (0,1)])
    inner = np.float32([[(left,top), (right,top), (right,bottom), (left,bottom)]])
    try:
        matrix = cv2.getPerspectiveTransform(unit, np.float32(original))
        pt = cv2.perspectiveTransform(inner, matrix)[0]
        pt = np.clip(pt, (0,0), (width-1, height-1))
        return tuple(validate_corners(pt.tolist(), size))
    except (cv2.error, ScanError):
        return original


def source_size(spec):
    return spec.source_size[::-1] if spec.rotation % 2 else spec.source_size


@dataclass
class WorkingImage:
    """A small raster with the original, oriented coordinate system."""
    pixels: Image.Image
    size: tuple

    @property
    def width(self):
        return self.size[0]

    @property
    def height(self):
        return self.size[1]

    def close(self):
        self.pixels.close()

    @classmethod
    def open(cls, spec):
        pixels = load_scan_page(spec)
        original = pixels.size
        try:
            if math.prod(original) > 24_000_000:
                pixels.thumbnail((2560, 2560), Image.Resampling.LANCZOS, reducing_gap=2)
            return cls(pixels, original)
        except Exception:
            pixels.close()
            raise

    def preview(self, spec):
        if spec.frame:
            return scan_image(self.pixels, spec.corners, mode=spec.mode, strength=spec.strength,
                              frame=spec.frame, preview_source=self.size)
        dimensions(spec.corners)
        points = spec.corners
        if self.pixels.size != self.size:
            x_scale = (self.pixels.width-1)/(self.width-1)
            y_scale = (self.pixels.height-1)/(self.height-1)
            points = [(x*x_scale, y*y_scale) for x,y in spec.corners]
            try:
                validate_corners(points, self.pixels.size)
            except ScanError:
                # A very small crop can be valid at full size but subpixel in
                # the proxy. Read that region directly instead of rejecting it.
                with load_scan_page(spec) as original:
                    x, y = map(math.floor, map(min, zip(*spec.corners)))
                    r, b = map(math.ceil, map(max, zip(*spec.corners)))
                    with original.crop((x, y, r+1, b+1)) as patch:
                        return scan_image(patch, [(u-x, v-y) for u,v in spec.corners],
                                          mode=spec.mode, strength=spec.strength)
        return scan_image(self.pixels, points, mode=spec.mode, strength=spec.strength)


def compose_display(result, size, spec):
    if spec.frame or not size:
        return _display_image(result)
    scale = min(1., 2000/max(size))
    with fit_page(result, tuple(round(n*scale) for n in size)) as fitted:
        return _display_image(fitted)


class PhotoSession(ScannerDialog):
    def _release_images(self):
        self.source_detail.detach()
        self.preview_detail.detach()
        super()._release_images()

    def _display_result(self, display):
        """Keep the same pixel coordinates when switching from preview to detail."""
        spec, sheet = self.current_page.spec, self.sheet_size
        native = sheet or dimensions(spec.corners)
        self.preview_detail.detach()
        self.preview_view.set_image(display, native)
        pixels = self.result_image if not sheet and self.result_image.size == native else None
        self.preview_detail.connect_photo(native, display.width(), pixels=pixels,
                                          loader=lambda: render_output(spec, sheet))
        self._set_preview_label()

    locked_target = None
    first_target = None

    @property
    def sheet_size(self):
        return self.locked_target or self.output_size.currentData()

    @staticmethod
    def _initial_frame(spec, target):
        """Initialise from the detected paper. Keep the free corners untouched."""
        width, height = source_size(spec)
        try:
            validate_corners(spec.corners, (width, height))
            xs, ys = zip(*spec.corners)
            bounds = (min(xs), min(ys), max(xs)+1, max(ys)+1)
        except ScanError:
            bounds = (0, 0, width, height)
        return CropFrame.fit(bounds, target)

    def _frame_for(self, page, target):
        """Reframe from the last manual selection, never a previously squeezed fit."""
        anchor = page.saved_frame
        if anchor is None:
            return self._initial_frame(page.spec, target)
        if anchor.target == target:
            return anchor
        width, height = source_size(page.spec)
        x0, y0, x1, y1 = anchor.box
        ratio = target[0] / target[1]
        h = min(math.sqrt((x1-x0) * (y1-y0) / ratio), height, width / ratio)
        w = min(width, h * ratio)
        x = min(width-w, max(0., (x0+x1-w)/2))
        y = min(height-h, max(0., (y0+y1-h)/2))
        return CropFrame((x, y, min(width, x+w), min(height, y+h)), target, manual=True)

    def _apply_lock(self):
        """Freeze one size for the batch. Panning and resizing affect only the crop."""
        target = None
        if self.lock_ratio.isChecked() and self.pages:
            if self.first_target is None:
                spec = self.pages[0].spec
                try:
                    validate_corners(spec.corners, source_size(spec))
                    self.first_target = dimensions(spec.corners)
                except ScanError:
                    self.first_target = source_size(spec)
            target = self.output_size.currentData() or self.first_target
        else:
            self.first_target = None
        self.locked_target = target
        first = self.first_target
        self.output_size.setItemText(2, f"首张  ·  {first[0]} × {first[1]}" if first else "原像素  ·  按各页裁边")
        for page in self.pages:
            frame = self._frame_for(page, target) if target else None
            if page.spec.frame != frame:
                page.spec = replace(page.spec, frame=frame)
                page.previewed_spec = None
        if self.current_page and self.source_image:
            self._show_box(self.current_page)
        self._update_page_list()
        self._refresh()

    def toggle_lock(self):
        if self.busy or not self.pages:
            return
        self._apply_lock()
        self.status_label.setText("整批已锁定同一比例。拖角缩放取景框，拖框内移动，暗色区域不会导出。"
                                  if self.locked_target else "已恢复自由四角，可分别拖动角点拉正纸张。")
        self.reveal.hide()

    def _corners_changed(self, points):
        if self._restoring or self.busy or not self.current_page:
            return
        page = self.current_page
        if not page.spec.frame:
            page.saved_frame = None
            return super()._corners_changed(points)
        frame = CropFrame((*points[0], *points[2]), self.locked_target, manual=True)
        if frame == page.spec.frame:
            return
        page.spec = replace(page.spec, frame=frame)
        page.saved_frame = frame
        self._validate_active_corners()
        self._invalidate()

    def reset_corners(self):
        if self.busy or self.source_image is None:
            return
        if not self.locked_target:
            return super().reset_corners()
        frame = CropFrame.fit((0, 0, *self.source_image.size), self.locked_target, manual=True)
        self.current_page.saved_frame = frame
        self.current_page.spec = replace(self.current_page.spec, frame=frame)
        self._show_box(self.current_page)

    def _auto_box(self, page, raw, rate):
        page.raw_box = raw
        page.corner_source = "automatic"
        original, message = raw
        new_box = inset(original, source_size(page.spec), rate)
        page.spec = replace(page.spec, corners=new_box)
        page.saved_frame = None
        if page.spec.frame:
            frame = self._initial_frame(page.spec, page.spec.frame.target)
            page.spec = replace(page.spec, frame=frame)
        if rate and new_box != original:
            page.corner_message = (f"仅可见边内收 {rate:.1%}，请手动核对缺失的纸边。"
                                   if "部分" in message else f"纸边已内收 {rate:.1%}。可拖动圆点微调四角。")
        else:
            page.corner_message = message

    def _show_box(self, page):
        self._restoring = True
        try:
            frame = page.spec.frame
            self.source_view.set_aspect(frame.ratio if frame else None)
            self.source_view.set_corners(frame.points if frame else page.spec.corners)
        finally:
            self._restoring = False
        self._validate_active_corners()
        self._invalidate()

    def change_inset(self):
        if not self.pages or self.busy:
            return
        rate = self.inset_combo.currentData()
        updated = 0
        active_changed = False
        for page in self.pages:
            if page.corner_source != "automatic" or page.error or (page.spec.frame and page.spec.frame.manual):
                continue
            old = page.spec
            self._auto_box(page, page.raw_box, rate)
            if old != page.spec:
                page.previewed_spec = None
                updated += 1
                active_changed |= page is self.current_page
        if active_changed and self.source_image:
            self._show_box(self.current_page)
        self._update_page_list()
        self._refresh()
        self.status_label.setText(f"已更新 {updated} 张自动裁边的照片。手动调整的四角保持不变。"
                                  if updated else "手动调整和整张图不受影响。点「自动找边」可重新应用内收。")

    def rotate_image(self):
        if self.busy or not self.source_image:
            return
        page = self.current_page
        spec = page.spec
        height = self.source_image.height

        def turn(points):
            return tuple((height - 1 - y, x) for x, y in points[-1:] + points[:-1])

        page.spec = replace(spec, rotation=(spec.rotation + 1) % 4, corners=turn(spec.corners))
        if page.saved_frame:
            x0, y0, x1, y1 = page.saved_frame.box
            page.saved_frame = CropFrame((height-y1, x0, height-y0, x1),
                                         page.saved_frame.target[::-1], manual=True)
        if spec.frame:
            page.spec = replace(page.spec, frame=self._frame_for(page, self.locked_target))
        if page.corner_source == "automatic":
            raw, message = page.raw_box
            page.raw_box = turn(raw), message
        self._invalidate()
        self.activate_page(self.current_index, busy_button=self.rotate_button, busy_text="旋转中…")

    def detect_corners(self):
        if self.busy or self.source_image is None:
            return
        page = self.current_page
        spec = page.spec
        def operation():
            with load_scan_page(spec) as photo:
                return self._detect_suggestion(photo)

        def done(found):
            if found.corners is None:
                self.status_label.setText(found.message + " 已保留当前四角。")
                self._schedule()
                return
            self._auto_box(page, (found.corners, found.message), self.inset_combo.currentData())
            self._show_box(page)

        self._start_job(operation, done, "正在重新查找纸边…", busy_button=self.auto_corners_button,
                        busy_text="找边中…")

    def _reset_lock(self):
        self.first_target = self.locked_target = None
        self.lock_ratio.blockSignals(True)
        self.lock_ratio.setChecked(False)
        self.lock_ratio.blockSignals(False)
        self.output_size.setItemText(2, "原像素  ·  按各页裁边")
        self.source_view.set_aspect(None)

    def load_paths(self, paths, append=False):
        if self.busy or not paths:
            return
        paths = list(paths)
        count = len(self.pages) if append else 0
        rate = self.inset_combo.currentData()
        def inspect():
            if count + len(paths) > MAX_SCAN_PAGES:
                raise ScanError(f"每批最多 {MAX_SCAN_PAGES} 页，请分批导入。")
            states = []
            for i, path in enumerate(paths, 1):
                self._progress(f"正在识别纸边   {i} / {len(paths)}")
                try:
                    src = _local_path(path).resolve()
                    photo, digest = read_photo(src)
                    with photo:
                        spec = ScanPageSpec(src, digest, photo.size, tuple(default_corners(*photo.size)))
                        found = self._detect_suggestion(photo)
                        page = _ScanPageState(spec, corner_message=found.message)
                        if found.corners:
                            self._auto_box(page, (found.corners, found.message), rate)
                        states.append(page)
                except (ScanError, OSError) as exc:
                    raise ScanError(f"未添加本批照片。{Path(path).name}：{exc}") from None
            return states

        def loaded(items):
            if not append:
                self.pages = []
            self.pages.extend(items)
            if not append:
                self._reset_lock()
            elif self.locked_target:
                for page in items:
                    page.spec = replace(page.spec, frame=self._initial_frame(page.spec, self.locked_target))
            self.last_export = None
            self.activate_page(count, busy_button=self.open_button, busy_text="添加中…")
        self._start_job(inspect, loaded, "正在添加照片…", busy_button=self.open_button, busy_text="添加中…")

    def activate_page(self, index, *, busy_button=None, busy_text=None):
        if self.busy or not 0 <= index < len(self.pages):
            return
        self._release_images()
        self._revision += 1
        self._result_revision = None
        self._corners_valid = False
        self.current_index = index
        page = self.pages[index]
        spec, ready, size = page.spec, page.previewed, self.sheet_size
        self.source_path = spec.source_path
        self._update_page_list()
        self.file_label.setText(self.source_path.name)
        self.corner_label.clear()
        self.preview_label.setText("正在读取照片…")

        def load():
            source = result = None
            try:
                source = WorkingImage.open(spec)
                display = _display_image(source.pixels)
                if ready:
                    result = source.preview(spec)
                return source, display, result, compose_display(result, size, spec) if result else None
            except Exception as exc:
                for item in (source, result):
                    if item is not None:
                        item.close()
                message = str(exc) if isinstance(exc, (ScanError, OSError)) else "照片读取失败，请重新添加。"
                raise _PageOperationError([(index, message)]) from None

        def loaded(value):
            page.error = None
            self._restore_active(value, page)
            source, display = value[:2]
            full = source.pixels if source.pixels.size == source.size else None
            self.source_detail.connect_photo(source.size, display.width(), pixels=full,
                                             loader=lambda: load_scan_page(spec))
            if ready:
                self._display_result(value[3])
            self._update_page_list()
            self.status_label.setText("已恢复本页设置和最新预览。" if ready else "请检查四角是否对齐纸边。")
        self._start_job(load, loaded, f"正在加载第 {index+1} 页…",
                        lambda _: self.preview_label.setText("请检查照片，或移除此页后重新添加。"),
                        busy_button=busy_button, busy_text=busy_text)

    def _set_preview_label(self):
        frame = self.current_page.spec.frame
        if frame:
            l, t, r, b = frame.box
            w, h = frame.target
            self.preview_label.setText(f"整批输出 {w} × {h} 像素  ·  等比缩放 {w / (r-l):.1%}")
            return
        native = dimensions(self.current_page.spec.corners)
        w, h = self.sheet_size or native
        info = "统一尺寸 · 等比补白" if self.sheet_size else "原像素"
        if self.result_image.size != native:
            info = "大图快速预览 · 导出时按原图处理"
        self.preview_label.setText(f"输出 {w} × {h} 像素  ·  {info}")

    def change_size(self):
        if self.busy or not self.pages:
            return
        if self.lock_ratio.isChecked():
            self.toggle_lock()
            return
        if self.export_button.isEnabled():
            display = compose_display(self.result_image, self.sheet_size, self.current_page.spec)
            self._display_result(display)
        self.status_label.setText("本批所有页面使用相同尺寸，内容等比缩放，空白处补白。"
                                  if self.sheet_size else "按各页裁边尺寸输出。勾选「锁定比例」可用首张尺寸统一整批。")
        self.reveal.hide()

    @staticmethod
    def _check_source(spec):
        path = _local_path(spec.source_path)
        if not path.is_file() or path.stat().st_size > MAX_FILE_BYTES:
            raise ScanError("找不到照片或照片大小已改变，请重新添加。")
        with path.open("rb") as stream:
            if file_digest(stream, "sha256").hexdigest() != spec.source_digest:
                raise ScanError("原照片已改变，请移除本页后重新添加。")

    def generate_preview(self):
        if self.busy or self.source_image is None or not self._corners_valid:
            return
        page, index = self.current_page, self.current_index
        photo, spec, size = self.source_image, page.spec, self.sheet_size
        self._result_revision = None
        self.preview_label.setText("正在生成扫描预览…")

        def render():
            try:
                self._check_source(spec)
            except (ScanError, OSError) as exc:
                raise _PageOperationError([(index, str(exc))]) from None
            result = photo.preview(spec)
            try:
                return result, compose_display(result, size, spec)
            except Exception:
                result.close()
                raise

        def ready(value):
            if self.result_image is not None:
                self.result_image.close()
            self.result_image, display = value
            self._result_revision = self._revision
            page.previewed_spec, page.error = spec, None
            self._display_result(display)
            self._update_page_list()
            self.status_label.setText("本页预览已生成。")

        def failed(error):
            page.previewed_spec = None
            self.preview_detail.detach()
            self.preview_view.clear_image()
            self.preview_label.setText("预览失败，请检查原照片和四角位置。")
            self._update_page_list()

        self._start_job(render, ready, "正在生成本页预览…", failed,
                        busy_button=self.preview_button, busy_text="生成中…")

    def export_to(self, destination):
        if self.export_button.isEnabled() and not self.busy:
            self._save_pages([self.current_index], destination, False)

    def export_pdf_to(self, destination):
        if self.batch_export_button.isEnabled() and not self.busy:
            self._save_pages(range(len(self.pages)), destination, True)

    def _save_pages(self, indices, destination, batch):
        selected = [(i, self.pages[i].spec) for i in indices]
        size = self.sheet_size

        def verify():
            errors = []
            for i, spec in selected:
                try:
                    self._check_source(spec)
                except (ScanError, OSError) as exc:
                    errors.append((i, str(exc)))
            if errors:
                raise _PageOperationError(errors)

        def write():
            verify()
            try:
                if batch:
                    return export_pages([spec for i, spec in selected], destination, size, self._progress)
                return export_page(selected[0][1], destination, size)
            except Exception:
                verify()
                raise

        def done(path):
            self.last_export = Path(path)
            prefix = f"已按列表顺序导出 {len(selected)} 页" if batch else "当前页已导出"
            self.status_label.setText(f"{prefix}  ·  {self.status_label.fontMetrics().elidedText(path.name, Qt.TextElideMode.ElideMiddle, 145)}")

        self._start_job(write, done, "正在按原图处理并导出…",
                        busy_button=self.batch_export_button if batch else self.export_button,
                        busy_text="正在导出…")
