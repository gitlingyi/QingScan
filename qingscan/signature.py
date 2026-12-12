"""Read a local signature into bounded RGBA memory without keeping source metadata."""
from io import BytesIO
import warnings

import numpy as np
from PIL import Image, ImageOps
from PySide6.QtGui import QImage

from workspace_core.scanning import MAX_FILE_BYTES as MAX_BYTES, MAX_PIXELS, MAX_SIDE, _local_path
from qingscan.photos import read_photo


MAX_RENDER = 1800
FORMATS = "签名图片 (*.png *.jpg *.jpeg *.heic *.heif)"


def _validate(image):
    if (min(image.size) < 2 or max(image.size) > MAX_SIDE
            or image.width * image.height > MAX_PIXELS):
        raise ValueError("签名图片尺寸不合适，请使用不超过 1.2 亿像素、单边 2 至 32000 像素的图片。")


def _alpha_thumbnail(image):
    """Downsize in aligned strips, without a second full-size premultiplied bitmap."""
    bounds = (0, 0, *image.size)
    if "A" in image.getbands() and max(image.size) > MAX_RENDER:
        # A small signature on a large transparent canvas should keep its detail.
        bounds = image.getbbox(alpha_only=True)
        if bounds is None:
            raise ValueError("图片完全透明，请重新选择签名图片。")
    x0, y0, x1, y1 = bounds
    w, h = x1 - x0, y1 - y0
    step = max(1, max(w, h) // MAX_RENDER)
    rows = max(1, 1_000_000 // (w * step)) * step
    with Image.new("RGBa", ((w + step - 1) // step, (h + step - 1) // step)) as reduced:
        for y in range(y0, y1, rows):
            with image.crop((x0, y, x1, min(y1, y + rows))) as strip:
                with strip.convert("RGBA") as rgba, rgba.convert("RGBa") as premult:
                    with premult.reduce(step) as band:
                        reduced.paste(band, (0, (y - y0) // step))
        reduced.thumbnail((MAX_RENDER, MAX_RENDER), Image.Resampling.LANCZOS)
        with reduced.convert("RGBA") as result:
            return np.array(result)


def _rgba(image):
    _validate(image)
    if max(image.size) > MAX_RENDER and ("A" in image.getbands() or "transparency" in image.info):
        pixels = _alpha_thumbnail(image)
    else:
        image.thumbnail((MAX_RENDER, MAX_RENDER), Image.Resampling.LANCZOS)
        with image.convert("RGBA") as rgba:
            pixels = np.array(rgba)
    if not pixels[:, :, 3].any():
        raise ValueError("图片完全透明，请重新选择签名图片。")
    # Transparent PNGs may contain hidden RGB samples. Never retain them.
    pixels[pixels[:, :, 3] == 0] = 0
    return pixels


def load_signature(path):
    """Preserve PNG transparency. Use the common photo loader for Apple images."""
    path = _local_path(path)
    if not path.is_file() or path.stat().st_size > MAX_BYTES:
        raise ValueError("请选择不超过 256 MiB 的本机签名图片。")
    ext = path.suffix.lower()
    if ext in {".heic", ".heif", ".jpg", ".jpeg"}:
        image, _ = read_photo(path)
        with image:
            return _rgba(image)
    if ext != ".png":
        raise ValueError("签名图片支持 PNG、JPG、HEIC 或 HEIF。")
    with path.open("rb") as stream:
        data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("签名图片超过 256 MiB，请先缩小。")
    # Pillow's hard decompression-bomb limit remains active. The stricter scan
    # limits are checked from the PNG header before decoding any pixels.
    with warnings.catch_warnings(), BytesIO(data) as stream:
        del data
        warnings.simplefilter("ignore", Image.DecompressionBombWarning)
        with Image.open(stream, formats=["PNG"]) as image:
            _validate(image)
            if getattr(image, "n_frames", 1) != 1:
                raise ValueError("请使用单张静态签名图片。")
            ImageOps.exif_transpose(image, in_place=True)
            return _rgba(image)


def signature_frame(pixels, remove_white):
    """Optionally remove light paper, then crop only fully transparent margins."""
    with Image.fromarray(pixels) as image:
        if remove_white:
            # Use the darkest channel so saturated red and blue strokes survive.
            darkest = pixels[:, :, :3].min(axis=2).astype(np.int32)
            coverage = np.clip((245 - darkest) * 255 // 200, 0, 255)
            alpha = (coverage * pixels[:, :, 3] // 255).astype(np.uint8)
            image.putalpha(Image.fromarray(alpha))
        bounds = image.getbbox(alpha_only=True)
        if not bounds:
            raise ValueError("去白底后没有可见笔迹，请保留原背景或换一张图片。")
        with image.crop(bounds) as cropped:
            raw = cropped.tobytes()
            frame = QImage(raw, cropped.width, cropped.height, 4 * cropped.width, QImage.Format.Format_RGBA8888)
            result = frame.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
    if result.isNull():
        raise ValueError("无法载入签名，请换一张图片。")
    return result
