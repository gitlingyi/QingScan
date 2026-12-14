"""Export rectified photos at a common width, fixed paper size or native size."""
from __future__ import annotations

import io
import os
from pathlib import Path

from PIL import Image

from qingscan import scanning as scan
from qingscan.photos import render_scan_page
from qingscan.scanning import ScanError, ScanPageSpec


UNIFORM_WIDTH = "uniform_width"
WIDTH_PX = 2480


def width_size(native: tuple[int, int]) -> tuple[int, int]:
    """Use the entire rectified page. Round the proportional height just once."""
    w, h = scan._check_size(native)
    height = (h * WIDTH_PX + w // 2) // w
    if not 2 <= height <= scan.MAX_SIDE:
        raise ScanError(f"等比缩放后高度为 {height} 像素，超出范围。请改选原像素或调整裁边。")
    return scan._check_size((WIDTH_PX, height))


def fit_page(image: Image.Image, size: tuple[int, int] | str | None) -> Image.Image:
    """Only the fixed paper presets can add white margins."""
    if size == UNIFORM_WIDTH:
        return image.resize(width_size(image.size), Image.Resampling.LANCZOS)
    if size is None:
        return image.copy()
    width, height = scan._check_size(size)
    if image.mode != "RGB":
        with scan._fresh_rgb(image) as rgb:
            return fit_page(rgb, (width, height))
    ratio = min(width / image.width, height / image.height)
    w = max(1, round(image.width * ratio))
    h = max(1, round(image.height * ratio))
    fitted = image.resize((w, h), Image.Resampling.LANCZOS)
    if (w, h) == (width, height):
        return fitted
    with fitted:
        page = Image.new("RGB", (width, height), "white")
        page.paste(fitted, ((width - w) // 2, (height - h) // 2))
        return page


def render_output(spec, size):
    # Never resample the screen preview. render_scan_page checks the original's
    # digest and orientation, then applies the saved corners and enhancement.
    if size is None:
        return render_scan_page(spec)
    with render_scan_page(spec) as original:
        return fit_page(original, size)


def export_page(spec: ScanPageSpec, destination, size=None) -> Path:
    """Save one PNG, JPEG or image-only PDF using the scanner's exclusive writer."""
    if size is not None and size != UNIFORM_WIDTH:
        size = scan._check_size(size)
    try:
        with render_output(spec, size) as page:
            return scan.export_scan(page, destination, source_path=spec.source_path)
    except MemoryError:
        raise ScanError("导出时内存不足，请减小输出尺寸后再试。") from None


def _encoded_page(spec, size):
    with render_output(spec, size) as page, io.BytesIO() as buf:
        if spec.mode == "bw":
            with page.convert("L") as grayscale:
                grayscale.save(buf, format="PNG")
        else:
            page.save(buf, format="JPEG", quality=95, subsampling=0)
        return buf.getvalue(), page.size


def export_pages(specs: list[ScanPageSpec], destination, size=None, progress=None) -> Path:
    """Resolve each PDF page independently from its actual rendered image."""
    if size is not None and size != UNIFORM_WIDTH:
        size = scan._check_size(size)
    if not isinstance(specs, list) or not 1 <= len(specs) <= scan.MAX_SCAN_PAGES:
        raise ScanError(f"每份 PDF 需包含 1 至 {scan.MAX_SCAN_PAGES} 页。")
    if progress is not None and not callable(progress):
        raise ScanError("导出进度回调无效。")
    ordered = tuple(specs)
    path = scan._local_path(destination)
    if path.suffix.lower() != ".pdf" or not path.parent.is_dir():
        raise ScanError("请在已有的本机文件夹中指定 PDF 文件名。")
    target = path.resolve()
    for spec in ordered:
        scan._check_page_identity(spec)
        if scan._local_path(spec.source_path).resolve() == target:
            raise ScanError("不能覆盖原始照片，请使用新的 PDF 文件名。")

    identity = writer = None
    try:
        import pymupdf

        with path.open("xb") as stream:
            stat = os.fstat(stream.fileno())
            identity = (stat.st_dev, stat.st_ino)
            total = 0
            with pymupdf.open() as document:
                for index, spec in enumerate(ordered, 1):
                    if progress is not None:
                        progress(f"正在生成第 {index}/{len(ordered)} 页扫描件…")
                    data, pixels = _encoded_page(spec, size)
                    total += len(data)
                    if total > scan.MAX_SCAN_PDF_IMAGE_BYTES:
                        raise ScanError("本批扫描图片合计超过 256 MiB，请拆分为较小批次后导出。")
                    page = document.new_page(width=pixels[0] * 72 / scan.PDF_DPI,
                                             height=pixels[1] * 72 / scan.PDF_DPI)
                    # The page has the exact same aspect as its image. Fill the
                    # complete box even when PDF point coordinates round slightly.
                    page.insert_image(page.rect, stream=data, keep_proportion=False)
                    del data
                if progress is not None:
                    progress(f"正在保存 {len(ordered)} 页 PDF…")
                document.set_metadata({})
                writer = scan._ReservedPdfStream(stream)
                document.save(writer, garbage=4, deflate=True)
                if writer.limit_exceeded:
                    raise ScanError("PDF 超过大小限制，请拆分为较小批次。")
            stream.flush()
            os.fsync(stream.fileno())
        return path
    except Exception as exc:
        # Only remove a file this call reserved and still owns.
        if identity is not None:
            try:
                stat = path.lstat()
                if identity == (stat.st_dev, stat.st_ino):
                    path.unlink()
            except OSError:
                pass
        if isinstance(exc, FileExistsError):
            raise ScanError("该文件已存在，请使用新的 PDF 文件名。") from None
        if writer is not None and writer.limit_exceeded:
            raise ScanError("PDF 超过大小限制，请拆分为较小批次。") from None
        if isinstance(exc, ScanError):
            raise
        if isinstance(exc, MemoryError):
            raise ScanError("导出时内存不足，请减小输出尺寸或减少页数。") from None
        raise ScanError("PDF 导出失败，请检查文件夹权限和磁盘空间。") from None
