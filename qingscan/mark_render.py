"""Bitmap-only composition. No original PDF objects ever enter the exported file."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import hashlib
import math
import os

from PIL import Image
from PySide6.QtCore import QBuffer, QIODevice, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QImage, QPainter

from qingscan.scanning import _check_size, _fresh_rgb, _local_path, ScanError
from qingscan.photos import read_photo
from qingscan.output import pdf_points

LIMIT = 256 * 1024 * 1024
PREVIEW_SIDE = 2560


class MarkError(ValueError):
    pass


def _pixels(image):
    """Convert a small preview or a single crop, never a full large photo."""
    if image.mode != "RGB" or "transparency" in image.info:
        with _fresh_rgb(image) as rgb:
            return _pixels(rgb)
    w, h = image.size
    data = image.tobytes()
    result = QImage(data, w, h, w * 3, QImage.Format.Format_RGB888).convertToFormat(QImage.Format.Format_RGB32)
    if result.isNull():
        raise MarkError("无法读取图像区域，请检查可用内存。")
    return result


@dataclass
class Source:
    path: Path | None
    digest: str | None
    count: int
    pdf: bytes | None = None
    frame: QImage | None = None
    photo: Image.Image | None = field(default=None, repr=False)
    pdf_width_mm: float | None = None

    @property
    def full_size(self):
        return self.photo.size if self.photo is not None else None

    @classmethod
    def _photo(cls, original, path=None, digest=None, *, pdf_width_mm=None):
        try:
            width, height = _check_size(original.size)
        except ScanError as exc:
            raise MarkError(str(exc)) from None
        if max(width, height) <= PREVIEW_SIDE:
            preview = _pixels(original)
        else:
            ratio = PREVIEW_SIDE / max(width, height)
            size = max(1, round(width * ratio)), max(1, round(height * ratio))
            with original.resize(size, Image.Resampling.LANCZOS, reducing_gap=2) as thumb:
                preview = _pixels(thumb)
        # A supplied scan belongs to the parent window. It stays read-only until
        # the dialog and its export thread have both finished.
        return cls(path, digest, 1, frame=preview, photo=original, pdf_width_mm=pdf_width_mm)

    @classmethod
    def load(cls, path=None, image=None, *, pdf_width_mm=None):
        if image is not None:
            return cls._photo(image, pdf_width_mm=pdf_width_mm)
        path = _local_path(path)
        if path.suffix.lower() != ".pdf":
            im, digest = read_photo(path)
            return cls._photo(im, path, digest)
        if not path.is_file() or path.stat().st_size > LIMIT:
            raise MarkError("请选择不超过 256 MiB 的本机 PDF。")
        with path.open("rb") as f:
            data = f.read(LIMIT + 1)
        if len(data) > LIMIT:
            raise MarkError("PDF 超过 256 MiB，请先拆分。")
        import pymupdf
        with pymupdf.open(stream=data, filetype="pdf") as doc:
            if not doc.is_pdf or doc.needs_pass:
                raise MarkError("无法直接编辑。请提供已解锁的 PDF 副本。")
            if not 1 <= len(doc) <= 500:
                raise MarkError("请提供 1 至 500 页的 PDF，较大的文件可先拆分。")
            return cls(path, hashlib.sha256(data).hexdigest(), len(doc), pdf=data)

    def verify(self):
        if self.path:
            with self.path.open("rb") as stream:
                if (os.fstat(stream.fileno()).st_size > LIMIT
                        or hashlib.file_digest(stream, "sha256").hexdigest() != self.digest):
                    raise MarkError("原件在编辑期间发生变化，请重新打开并核对。")

    def page(self, index, doc=None):
        if self.pdf is None:
            pixels = self.full_size or self.frame.size().toTuple()
            return self.frame, *pdf_points(pixels, self.pdf_width_mm)
        import pymupdf
        if doc is None:
            with pymupdf.open(stream=self.pdf, filetype="pdf") as opened:
                return self.page(index, opened)
        page = doc[index]
        w, h = page.rect.width, page.rect.height
        if min(w, h) < 1 or max(w, h) > 14400:
            raise MarkError(f"第 {index+1} 页尺寸异常，请检查 PDF。")
        scale = min(200 / 72, math.sqrt(14_000_000 / (w * h)), 16000 / max(w, h))
        pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), colorspace=pymupdf.csRGB, alpha=False)
        samples = pix.samples
        img = QImage(samples, pix.width, pix.height, pix.stride, QImage.Format.Format_RGB888)
        return img.convertToFormat(QImage.Format.Format_RGB32), w, h

    def region(self, box, marks, index=0):
        """Return the exact half-open source rectangle, with all marks flattened."""
        if not 0 <= index < self.count:
            raise MarkError("当前页不存在。")
        frame = None if self.photo is not None else self.page(index)[0]
        width, height = self.full_size or frame.size().toTuple()
        x0, y0, x1, y1 = box
        if not (0 <= x0 < x1 <= width and 0 <= y0 < y1 <= height):
            raise MarkError("局部预览范围超出原图。")
        if frame is not None:
            result = frame.copy(x0, y0, x1 - x0, y1 - y0)
        else:
            with self.photo.crop(box) as patch:
                result = _pixels(patch)
        return _paint(result, marks, index, (width, height), offset=(x0, y0))


@dataclass(frozen=True, eq=False)
class Mark:
    kind: str
    page: int
    rect: QRectF
    text: str = ""
    color: str = "#19314f"
    size: int = 32
    opacity: int = 20
    repeat: bool = True
    signature: QImage | None = None


def font_for(px):
    font = QFont("Microsoft YaHei")
    font.setPixelSize(max(1, round(px)))
    font.setWeight(QFont.Weight.DemiBold)
    return font


def note_rect(text, size, w, h):
    """Fit one line to the available width, including a small white margin."""
    px = max(2, round(w * size / 1000))
    while True:
        fm = QFontMetricsF(font_for(px))
        width = math.ceil(fm.horizontalAdvance(text) + px * 0.8)
        height = math.ceil(fm.height() + px * 0.44)
        if width <= w and height <= h:
            return QRectF(0, 0, width, height), px
        if px <= 2:
            raise MarkError("文字超过页面宽度，请缩短批注。")
        px = max(2, min(px - 1, int(px * min(w / width, h / height))))


def _watermark(painter, mark, width, height):
    painter.save()
    try:
        px = max(1, round(min(width, height) * mark.size / 1000))
        fm = QFontMetricsF(font_for(px))
        cap = min(width, height) * (0.45 if mark.repeat else 0.94)
        px = max(1, int(px * min(1, cap / max(1, fm.horizontalAdvance(mark.text)))))
        painter.setFont(font_for(px))
        painter.setPen(QColor(mark.color))
        painter.setOpacity(mark.opacity / 100)
        painter.translate(width / 2, height / 2)
        painter.rotate(-28)
        area = QRectF(-cap * 0.55, -px, cap * 1.1, 2 * px)
        if not mark.repeat:
            painter.drawText(area, Qt.AlignmentFlag.AlignCenter, mark.text)
            return
        delta = max(1, min(width, height))
        n = math.ceil(math.hypot(width, height) / delta)
        for j in range(-min(80, n * 2), min(80, n * 2) + 1):
            for i in range(-min(50, n), min(50, n) + 1):
                painter.drawText(area.translated(delta * (i * .54 + (j % 2) * .27), delta * j * .26),
                                 Qt.AlignmentFlag.AlignCenter, mark.text)
    finally:
        painter.restore()


def compose(image, marks, index, full_size=None):
    """Map original pixel coordinates onto the preview, keeping masks opaque."""
    return _paint(image.copy(), marks, index, full_size or image.size().toTuple())


def _paint(result, marks, index, full_size, offset=None):
    if result.isNull():
        raise MarkError("当前图片太大，无法生成预览。")
    width, height = full_size
    painter = QPainter(result)
    try:
        if offset is None:
            painter.scale(result.width() / width, result.height() / height)
        else:
            painter.translate(-offset[0], -offset[1])
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        visible = [m for m in marks if m.page == index]
        for m in visible:
            if m.kind == "watermark":
                _watermark(painter, m, width, height)
            elif m.kind == "note":
                painter.fillRect(m.rect, QColor("#fff4c0"))
                painter.setFont(font_for(m.size))
                painter.setPen(QColor(m.color))
                painter.drawText(m.rect, Qt.AlignmentFlag.AlignCenter, m.text)
            elif m.kind == "sign":
                painter.drawImage(m.rect, m.signature)
        # Outward alignment in both spaces protects partial edge pixels. Paint
        # these last so signatures, text and watermarks cannot obscure the mask.
        transform = painter.worldTransform()
        painter.resetTransform()
        for m in visible:
            if m.kind == "redact":
                rect = transform.mapRect(QRectF(m.rect.normalized().toAlignedRect()))
                painter.fillRect(rect.toAlignedRect(), QColor("#000000"))
    finally:
        painter.end()
    return result


def encode(image, fmt):
    buf = QBuffer()
    if not buf.open(QIODevice.OpenModeFlag.WriteOnly) or not image.save(buf, fmt, 96 if fmt == "JPG" else -1):
        raise MarkError("图片编码失败，请尝试其他格式。")
    return bytes(buf.data())


def export_copy(source, marks, destination, progress=None):
    """From a fixed memory snapshot, exclusively write a new flattened file."""
    path = _local_path(destination)
    suffix = path.suffix.lower()
    if suffix not in {".pdf", ".png", ".jpg", ".jpeg"} or (source.count != 1 and suffix != ".pdf"):
        raise MarkError("多页文件请导出为 PDF。")
    if source.path and path.resolve() == source.path.resolve():
        raise MarkError("为保护原件，请换一个文件名。")
    source.verify()
    owned = None
    try:
        with path.open("xb") as stream:
            st = os.fstat(stream.fileno())
            owned = st.st_dev, st.st_ino
            if source.photo is not None:
                from .mark_tiles import write_photo
                if progress:
                    progress(1)
                write_photo(stream, source, tuple(marks), suffix)
            elif suffix != ".pdf":
                result = compose(source.page(0)[0], marks, 0)
                stream.write(encode(result, "PNG" if suffix == ".png" else "JPG"))
            else:
                from contextlib import nullcontext
                import pymupdf
                total = 0
                ctx = pymupdf.open(stream=source.pdf, filetype="pdf") if source.pdf else nullcontext()
                with ctx as old, pymupdf.open() as new:
                    for i in range(source.count):
                        if progress:
                            progress(i + 1)
                        original, w, h = source.page(i, old)
                        data = encode(compose(original, marks, i), "PNG")
                        total += len(data)
                        if total > LIMIT:
                            raise MarkError("输出图片合计超过 256 MiB，请先拆分 PDF 再标注。")
                        page = new.new_page(width=w, height=h)
                        page.insert_image(page.rect, stream=data, keep_proportion=False)
                        del original, data
                    new.set_metadata({})
                    stream.write(new.tobytes(garbage=4, deflate=True))
            stream.flush()
            os.fsync(stream.fileno())
        source.verify()
        return path
    except Exception as exc:
        if owned is not None:
            try:
                now = path.lstat()
                if owned == (now.st_dev, now.st_ino):
                    path.unlink()
            except OSError:
                pass
        if isinstance(exc, FileExistsError):
            raise MarkError("此文件已存在，请使用新的文件名。") from None
        raise
