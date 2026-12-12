"""HEIF reader scoped to the standalone QingScan process.

All scan entry points call the same byte-snapshot reader, including the PDF
renderer. Keep the workspace's default formats and its installation unchanged.
"""
from hashlib import sha256
import io
from pathlib import Path
import sys
import warnings

from PIL import Image
from workspace_core import scanning

HEIF = frozenset({".heic", ".heif"})
PHOTO_SUFFIXES = HEIF | {".png", ".jpg", ".jpeg"}
PHOTO_FILTER = "照片 (*.jpg *.jpeg *.png *.heic *.heif)"


def _heif_open(stream):
    # The private Windows runtime is only imported for actual HEIF inputs.
    directory = str(Path(__file__).resolve().parent / "heif_runtime")
    if directory not in sys.path:
        sys.path.insert(0, directory)
    try:
        import pillow_heif
        pillow_heif.options.THUMBNAILS = False
        pillow_heif.options.DEPTH_IMAGES = False
        pillow_heif.options.AUX_IMAGES = False
        # The decoder applies the HEIF rotation / mirror transforms itself.
        return pillow_heif.HeifImageFile(stream)
    except ImportError:
        raise scanning.ScanError("轻扫的 HEIC 解码组件缺失。可先将照片导出为 JPG 或 PNG。") from None


def read_photo(path, expected_digest=None):
    if Path(path).suffix.lower() not in HEIF:
        return scanning._read_scan_snapshot(path, expected_digest)
    source = scanning._local_path(path)
    limit = scanning.MAX_FILE_BYTES
    try:
        if not source.is_file():
            raise scanning.ScanError("找不到本机照片，请重新选择。")
        if source.stat().st_size > limit:
            raise scanning.ScanError("图片文件超过 256 MiB，请先缩小文件。")
        with source.open("rb") as file:
            raw = file.read(limit + 1)
        if len(raw) > limit:
            raise scanning.ScanError("图片文件超过 256 MiB，请先缩小文件。")
        digest = sha256(raw).hexdigest()
        if expected_digest is not None and digest != expected_digest:
            raise scanning.ScanError("原照片已改变，请移除本页后重新添加。")
        with warnings.catch_warnings(), io.BytesIO(raw) as stream:
            del raw
            warnings.simplefilter("ignore", Image.DecompressionBombWarning)
            with _heif_open(stream) as image:
                scanning._check_size(image.size)
                if image.n_frames != 1:
                    raise scanning.ScanError("这份 HEIF 内有多张独立图片，请拆为单张后添加。")
                image.load()
                scanning._check_size(image.size)
                return scanning._fresh_rgb(image), digest
    except scanning.ScanError:
        raise
    except MemoryError:
        raise scanning.ScanError("内存不足，请缩小这张 HEIC 照片后重试。") from None
    except (OSError, ValueError, SyntaxError, RuntimeError, EOFError, Image.DecompressionBombError):
        raise scanning.ScanError("未能读取 HEIC 照片，请确认文件完整，或先另存为 JPG、PNG。") from None


def load_scan_page(spec):
    """Decode only HEIF here. Delegate all built-in photo formats unchanged."""
    if Path(spec.source_path).suffix.lower() not in HEIF:
        return scanning.load_scan_page(spec)
    scanning._check_page_identity(spec)
    image, _ = read_photo(spec.source_path, spec.source_digest)
    if image.size != tuple(spec.source_size):
        image.close()
        raise scanning.ScanError("原照片尺寸已改变，请重新添加。")
    if not spec.rotation:
        return image
    with image:
        return image.transpose((None, Image.Transpose.ROTATE_270, Image.Transpose.ROTATE_180,
                                Image.Transpose.ROTATE_90)[spec.rotation])


def render_scan_page(spec):
    with load_scan_page(spec) as source:
        return scanning.scan_image(source, spec.corners, mode=spec.mode, strength=spec.strength)
