"""Place rectified rasters on PDF pages independently of their pixel dimensions."""
from __future__ import annotations

from contextlib import ExitStack
import io
import os
from pathlib import Path

from PIL import Image, PngImagePlugin

from qingscan import scanning as scan
from qingscan.photos import render_scan_page
from qingscan.scanning import ScanError, ScanPageSpec


EQUAL_WIDTH = "equal_width"
A4_PORTRAIT = (2480, 3508)
A4_LANDSCAPE = (3508, 2480)
PDF_WIDTH_MM = 210
LOSSLESS = "lossless"
COMPACT = "compact"


def _validate_options(size, quality):
    if size not in (EQUAL_WIDTH, A4_PORTRAIT, A4_LANDSCAPE):
        raise ScanError("请选择统一宽度、A4 竖版或 A4 横版。")
    if quality not in (LOSSLESS, COMPACT):
        raise ScanError("请选择高清无损或精简压缩。")


def pdf_points(pixels, width_mm=None) -> tuple[float, float]:
    """Page dimensions in PDF points. Mapping the image does not resample it."""
    w, h = scan._check_size(pixels)
    if width_mm is None:
        return w * 72 / scan.PDF_DPI, h * 72 / scan.PDF_DPI
    width = width_mm * 72 / 25.4
    height = width * h / w
    if not (1 <= width <= 14400 and 1 <= height <= 14400):
        raise ScanError("按 210 毫米等宽排版后页高超限，请改选 A4 或分段扫描。")
    return width, height


def fit_page(image: Image.Image, size: tuple[int, int]) -> Image.Image:
    """Fit an A4 sheet or its preview, preserving aspect ratio and centring margins."""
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
    if size == EQUAL_WIDTH:
        return render_scan_page(spec)
    with render_scan_page(spec) as original:
        return fit_page(original, size)


def export_page(spec: ScanPageSpec, destination, size=EQUAL_WIDTH, *, quality=LOSSLESS) -> Path:
    """Single and merged PDFs use the same encoder. PNG/JPEG use their own format."""
    _validate_options(size, quality)
    if scan._local_path(destination).suffix.lower() == ".pdf":
        return export_pages([spec], destination, size, quality=quality)
    try:
        with render_output(spec, size) as page:
            return scan.export_scan(page, destination, source_path=spec.source_path)
    except MemoryError:
        raise ScanError("导出时内存不足，请减小输出尺寸后再试。") from None


def _encode_pdf_image(spec, size, quality):
    """Finish layout before selecting the PDF image codec."""
    with render_output(spec, size) as page, ExitStack() as stack:
        if spec.mode == "bw" and size == EQUAL_WIDTH:
            image = stack.enter_context(page.convert("1", dither=Image.Dither.NONE))
        elif spec.mode in ("gray", "bw"):
            # A4 resizing can introduce antialiased edges on a binary source.
            image = stack.enter_context(page.convert("L"))
        else:
            image = page
        if quality == COMPACT and spec.mode != "bw":
            with io.BytesIO() as buf:
                image.save(buf, "JPEG", quality=95, subsampling=0, optimize=True)
                return buf.getvalue(), image.size, image.mode, "DCTDecode"

        # PNG IDAT already contains a complete zlib stream using PNG filters.
        # Embed only its image data. This avoids a second full RGB decode and
        # does not copy the source file's palette, metadata or extra images.
        chunks = PngImagePlugin.getchunks(image, compress_level=6)
        data = b"".join(data for tag, data, _ in chunks if tag == b"IDAT")
        if not data:
            raise ScanError("无法无损编码当前页，请检查照片。")
        return data, image.size, image.mode, "FlateDecode"


def _place_pdf_image(document, data, pixels, mode, codec, size):
    """Place the entire raster edge to edge, with a common width or A4 at 300 dpi."""
    width, height = pdf_points(pixels, PDF_WIDTH_MM if size == EQUAL_WIDTH else None)
    page = document.new_page(width=width, height=height)
    colors = 3 if mode == "RGB" else 1
    space = "DeviceRGB" if colors == 3 else "DeviceGray"
    bits = 1 if mode == "1" else 8
    w, h = pixels
    ref = document.get_new_xref()
    document.update_object(ref, f"<< /Type /XObject /Subtype /Image /Width {w} /Height {h} "
                               f"/ColorSpace /{space} /BitsPerComponent {bits} >>")
    document.update_stream(ref, data, compress=False)
    document.xref_set_key(ref, "Filter", "/" + codec)
    if codec == "FlateDecode":
        document.xref_set_key(ref, "DecodeParms", f"<< /Predictor 15 /Colors {colors} "
                              f"/Columns {w} /BitsPerComponent {bits} >>")
    document.xref_set_key(page.xref, "Resources", f"<< /XObject << /Scan {ref} 0 R >> >>")
    draw = document.get_new_xref()
    document.update_object(draw, "<< >>")
    # Use the actual page dimensions. Do not separately round the placement
    # matrix and leave a thin uncovered strip at a fractional point boundary.
    commands = f"q\n{page.rect.width:.8f} 0 0 {page.rect.height:.8f} 0 0 cm\n/Scan Do\nQ\n"
    document.update_stream(draw, commands.encode("ascii"))
    page.set_contents(draw)


def export_pages(specs: list[ScanPageSpec], destination, size=EQUAL_WIDTH, progress=None, *,
                 quality=LOSSLESS) -> Path:
    """Use one layout and quality selection throughout a batch."""
    _validate_options(size, quality)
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
                    data, pixels, mode, codec = _encode_pdf_image(spec, size, quality)
                    total += len(data)
                    if total > scan.MAX_SCAN_PDF_IMAGE_BYTES:
                        if quality == LOSSLESS:
                            raise ScanError("无损图片合计超过 256 MiB，请选择「精简压缩」或分批导出。")
                        raise ScanError("本批扫描图片合计超过 256 MiB，请拆分为较小批次后导出。")
                    _place_pdf_image(document, data, pixels, mode, codec, size)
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
