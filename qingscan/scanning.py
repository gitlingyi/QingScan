"""Local document edge detection, perspective correction and image export.

Corner coordinates refer to pixel centres and are ordered clockwise on screen:
top-left, top-right, bottom-right, bottom-left. No OCR or text layer is added.
"""
from __future__ import annotations

import io
import hashlib
import math
import numbers
import os
import warnings
from xml.etree import ElementTree
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageOps


MAX_FILE_BYTES = 256 * 1024 * 1024
MAX_PIXELS = 120_000_000
MAX_SIDE = 32_000
MIN_EDGE = 16.0
PDF_DPI = 300
MAX_SCAN_PAGES = 100
MAX_SCAN_PDF_IMAGE_BYTES = 256 * 1024 * 1024
MAX_SCAN_PDF_BYTES = MAX_SCAN_PDF_IMAGE_BYTES + 16 * 1024 * 1024
_INPUT_SUFFIXES = {".jpg", ".jpeg", ".png"}
_OUTPUT_SUFFIXES = _INPUT_SUFFIXES | {".pdf"}


class ScanError(ValueError):
    """A photo scan request that cannot safely be completed."""


@dataclass(frozen=True)
class CropFrame:
    """Axis-aligned pixel edges in the oriented source, and one batch output size."""
    box: tuple[float, float, float, float]
    target: tuple[int, int]
    manual: bool = False

    @property
    def ratio(self):
        return self.target[0] / self.target[1]

    @property
    def points(self):
        l, t, r, b = self.box
        return ((l, t), (r, t), (r, b), (l, b))

    def check(self, source_size):
        _check_size(self.target)
        w, h = source_size
        l, t, r, b = self.box
        if not (0 <= l < r <= w and 0 <= t < b <= h
                and math.isclose((r-l)/(b-t), self.ratio, rel_tol=1e-7)):
            raise ScanError("请调整取景框，使四角位于照片内并保持锁定比例。")

    @classmethod
    def fit(cls, bounds, target, *, manual=False):
        """Largest centred rectangle of the required ratio inside these bounds."""
        l, t, r, b = bounds
        ratio = target[0] / target[1]
        if (r-l) > (b-t) * ratio:
            margin = ((r-l) - (b-t)*ratio) / 2
            l, r = l + margin, r - margin
        else:
            margin = ((b-t) - (r-l)/ratio) / 2
            t, b = t + margin, b - margin
        return cls((l, t, r, b), target, manual)


@dataclass(frozen=True)
class ScanPageSpec:
    """Immutable page settings bound to the original file's exact bytes.

    ``source_size`` is the EXIF-oriented size before UI rotation. ``corners``
    refer to the rotated image. Construction deliberately permits temporary
    invalid corners while the user drags them; rendering validates geometry.
    """

    source_path: Path
    source_digest: str
    source_size: tuple[int, int]
    corners: tuple[tuple[float, float], ...]
    rotation: int = 0
    mode: str = "color"
    strength: float = 70
    frame: CropFrame | None = None


@dataclass(frozen=True)
class CornerDetection:
    """A conservative paper-boundary suggestion, or an explicit fallback."""

    corners: tuple[tuple[float, float], ...] | None
    message: str


def _ordered_quad(points: np.ndarray) -> np.ndarray:
    points = np.asarray(points, dtype=np.float32).reshape(4, 2)
    center = points.mean(axis=0)
    order = np.argsort(np.arctan2(points[:, 1] - center[1], points[:, 0] - center[0]))
    points = points[order]
    # Clockwise in screen coordinates, beginning at the top-left corner.
    start = min(range(4), key=lambda i: (float(points[i].sum()), float(points[i, 1])))
    return np.roll(points, -start, axis=0)


def _quad_overlap(first: np.ndarray, second: np.ndarray) -> float:
    overlap, _ = cv2.intersectConvexConvex(first.astype(np.float32), second.astype(np.float32))
    union = abs(cv2.contourArea(first)) + abs(cv2.contourArea(second)) - overlap
    return float(overlap / union) if union > 0 else 0.0


def _paper_candidate_score(points: np.ndarray, gray: np.ndarray,
                           edge_distance: np.ndarray) -> tuple[float, float] | None:
    """Require evidence on all four sides, not just a rectangular contour."""
    height, width = gray.shape
    area = abs(float(cv2.contourArea(points)))
    fraction = area / (width * height)
    if not 0.14 <= fraction <= 0.965:
        return None
    margin = max(2.0, min(width, height) * 0.006)
    if (np.any(points[:, 0] < margin) or np.any(points[:, 0] > width - 1 - margin)
            or np.any(points[:, 1] < margin) or np.any(points[:, 1] > height - 1 - margin)):
        # A frame-clipped page has no observable fourth boundary. Do not invent
        # one from the image boundary, text rows or a nearby table border.
        return None
    edges = np.roll(points, -1, axis=0) - points
    lengths = np.linalg.norm(edges, axis=1)
    if min(lengths) < max(16.0, min(width, height) * 0.09):
        return None
    aspect = (lengths[0] + lengths[2]) / (lengths[1] + lengths[3])
    if not 0.25 <= aspect <= 4.0:
        return None
    if min(lengths[0], lengths[2]) / max(lengths[0], lengths[2]) < 0.3:
        return None
    if min(lengths[1], lengths[3]) / max(lengths[1], lengths[3]) < 0.3:
        return None
    try:
        validate_corners(points.tolist(), (width, height))
    except ScanError:
        return None

    band = max(2.5, min(width, height) * 0.006)
    tolerance = max(2.0, max(width, height) * 0.0025)
    support, contrast, agreement, inside_levels = [], [], [], []
    for start, vector, length in zip(points, edges, lengths):
        normal = np.array([-vector[1], vector[0]], dtype=np.float32) / length
        samples = max(32, min(400, round(float(length) * 0.8)))
        positions = start[None, :] + np.linspace(0.08, 0.92, samples)[:, None] * vector[None, :]
        distances = cv2.remap(edge_distance, positions[:, 0].astype(np.float32)[None, :],
                              positions[:, 1].astype(np.float32)[None, :], cv2.INTER_LINEAR)
        support.append(float(np.mean(distances <= tolerance)))

        offsets = np.array([band, band * 2.2, band * 4.5], dtype=np.float32)
        inner = positions[None, :, :] + offsets[:, None, None] * normal[None, None, :]
        outer = positions[None, :, :] - offsets[:, None, None] * normal[None, None, :]
        valid = ((outer[:, :, 0] >= 0) & (outer[:, :, 0] <= width - 1)
                 & (outer[:, :, 1] >= 0) & (outer[:, :, 1] <= height - 1)
                 & (inner[:, :, 0] >= 0) & (inner[:, :, 0] <= width - 1)
                 & (inner[:, :, 1] >= 0) & (inner[:, :, 1] <= height - 1))
        valid_columns = valid.all(axis=0)
        if float(valid_columns.mean()) < 0.8:
            return None
        inner_values = cv2.remap(gray, inner[:, :, 0].astype(np.float32),
                                 inner[:, :, 1].astype(np.float32), cv2.INTER_LINEAR).astype(np.float32)
        outer_values = cv2.remap(gray, outer[:, :, 0].astype(np.float32),
                                 outer[:, :, 1].astype(np.float32), cv2.INTER_LINEAR).astype(np.float32)
        # A table's inside contour can have black border ink immediately on its
        # outside. Require the contrast to persist beyond that narrow stroke:
        # use the brightest sampled exterior and robust interior at each point,
        # rather than averaging black ink with the white paper farther away.
        exterior = outer_values[:, valid_columns].max(axis=0)
        interior = np.median(inner_values[:, valid_columns], axis=0)
        delta = interior - exterior
        contrast.append(float(np.median(delta)))
        agreement.append(float(np.mean(delta > 6)))
        inside_levels.append(float(np.median(interior)))

    # Interior tables typically have white paper on both sides of their border.
    # Looking beyond the actual ink stroke prevents a black line from supplying
    # the paper-versus-background contrast needed here.
    if min(support) < 0.45 or np.mean(support) < 0.72:
        return None
    if sum(value >= 6 for value in contrast) < 3 or min(contrast) < -8:
        return None
    if np.median(contrast) < 10 or sum(value >= 0.52 for value in agreement) < 3:
        return None
    if np.median(inside_levels) < 90:
        return None
    score = (0.45 * float(np.mean(support))
             + 0.35 * min(1.0, float(np.median(contrast)) / 50.0)
             + 0.20 * min(1.0, fraction / 0.65))
    return score, fraction


def _border_line_has_step(gray: np.ndarray, endpoints: np.ndarray, side: str) -> bool:
    """Distinguish a surface boundary from ink with paper on both sides."""
    height, width = gray.shape
    normal = np.array({"top": (0, 1), "bottom": (0, -1),
                       "left": (1, 0), "right": (-1, 0)}[side], dtype=np.float32)
    positions = np.linspace(endpoints[0], endpoints[1], 64, dtype=np.float32)
    inner_samples, outer_samples, validity = [], [], []
    for distance in (3.0, 8.0, 16.0):
        inner, outer = positions + distance * normal, positions - distance * normal
        valid = ((outer[:, 0] >= 0) & (outer[:, 0] < width - 1)
                 & (outer[:, 1] >= 0) & (outer[:, 1] < height - 1)
                 & (inner[:, 0] >= 0) & (inner[:, 0] < width - 1)
                 & (inner[:, 1] >= 0) & (inner[:, 1] < height - 1))
        validity.append(valid)
        for points, target in ((inner, inner_samples), (outer, outer_samples)):
            sampled = cv2.remap(gray, points[:, 0][None, :], points[:, 1][None, :],
                                cv2.INTER_LINEAR).astype(np.float32)[0]
            target.append(np.where(valid, sampled, -np.inf))
    valid = np.any(validity, axis=0)
    if float(valid.mean()) < 0.55:
        return False
    # Taking the brightest available samples on each side removes narrow black
    # borders from the comparison. Near the photo edge fewer samples are valid;
    # their absence is not filled with a fabricated exterior colour.
    delta = (np.max(inner_samples, axis=0)[valid]
             - np.max(outer_samples, axis=0)[valid])
    return bool(np.median(np.abs(delta)) >= 4.0 and np.mean(np.abs(delta) >= 5) >= 0.45)


def _fit_border_side(segments: list[np.ndarray], side: str,
                     size: tuple[int, int]) -> tuple[float, float] | None:
    """Fit an outward-biased boundary from a long set of visible segments."""
    width, height = size
    horizontal = side in {"top", "bottom"}
    tangent_axis, normal_axis = (0, 1) if horizontal else (1, 0)
    tangent_extent, normal_extent = (width, height) if horizontal else (height, width)
    if not segments:
        return None
    # Group by observed position, not by a segment's extrapolation across the
    # whole frame: a curved edge can have very different local slopes.
    ordered = sorted(segments, key=lambda item: float(item[:, normal_axis].mean()))
    groups: list[list[np.ndarray]] = []
    for segment in ordered:
        location = float(segment[:, normal_axis].mean())
        if (not groups or location - float(groups[-1][-1][:, normal_axis].mean())
                > normal_extent * 0.025):
            groups.append([segment])
        else:
            groups[-1].append(segment)
    reliable = []
    for group in groups:
        intervals = sorted((float(item[:, tangent_axis].min()), float(item[:, tangent_axis].max()))
                           for item in group)
        start, end = intervals[0]
        coverage = 0.0
        for next_start, next_end in intervals[1:]:
            if next_start <= end:
                end = max(end, next_end)
            else:
                coverage += end - start
                start, end = next_start, next_end
        coverage += end - start
        span = max(interval[1] for interval in intervals) - min(interval[0] for interval in intervals)
        fragmented_but_spread = (len(group) >= 3 and coverage >= tangent_extent * 0.32
                                 and span >= tangent_extent * 0.65)
        if ((coverage < tangent_extent * 0.38 or span < tangent_extent * 0.60)
                and not fragmented_but_spread):
            continue
        samples = np.concatenate([np.linspace(item[0], item[1], max(4, round(
            float(np.linalg.norm(item[1] - item[0])) / 8)), dtype=np.float64) for item in group])
        tangent, normal = samples[:, tangent_axis], samples[:, normal_axis]
        slope, intercept = np.polyfit(tangent, normal, 1)
        residual = normal - (slope * tangent + intercept)
        # A straight four-corner approximation cannot follow curled paper. Bias
        # it outward instead of cutting into the visible sheet to follow a curl.
        outward = side in {"top", "left"}
        intercept += float(np.percentile(residual, 10 if outward else 90))
        intercept += -2.0 if outward else 2.0
        if abs(slope) > 0.22:
            continue
        location = float(np.median(normal))
        reliable.append((location, float(slope), float(intercept)))
    if not reliable:
        return None
    # The outer long boundary wins over a nearby logo or table. Short isolated
    # rectangles have already failed the coverage and extent requirements.
    selected = min(reliable) if side in {"top", "left"} else max(reliable)
    return selected[1], selected[2]


def _detect_near_frame_document(gray: np.ndarray,
                                original_size: tuple[int, int]) -> CornerDetection:
    """Fallback for large sheets with weak, interrupted or frame-clipped edges.

    Missing sides remain on the photograph boundary. This is a conservative
    suggestion about visible content, never a reconstruction of off-frame paper.
    """
    fallback = CornerDetection(None, "未找到可靠的纸张边缘，请手动调整四角。")
    height, width = gray.shape
    if min(width, height) < 64:
        return fallback
    detected = cv2.createLineSegmentDetector(cv2.LSD_REFINE_STD).detect(gray)[0]
    if detected is None:
        return fallback
    by_side: dict[str, list[np.ndarray]] = {name: [] for name in ("top", "right", "bottom", "left")}
    for item in detected.reshape(-1, 4):
        endpoints = np.asarray(item, dtype=np.float32).reshape(2, 2)
        dx, dy = endpoints[1] - endpoints[0]
        length = float(math.hypot(dx, dy))
        side = None
        if abs(dx) > 5 and abs(dy / dx) < 0.20 and length >= width * 0.035:
            if float(endpoints[:, 1].max()) < height * 0.14:
                side = "top"
            elif float(endpoints[:, 1].min()) > height * 0.86:
                side = "bottom"
        elif abs(dy) > 5 and abs(dx / dy) < 0.35 and length >= height * 0.035:
            if float(endpoints[:, 0].max()) < width * 0.14:
                side = "left"
            elif float(endpoints[:, 0].min()) > width * 0.86:
                side = "right"
        if side is not None and _border_line_has_step(gray, endpoints, side):
            by_side[side].append(endpoints)
    sides = {side: fitted for side, segments in by_side.items()
             if (fitted := _fit_border_side(segments, side, (width, height))) is not None}
    if len(sides) < 2:
        if sides:
            return CornerDetection(None, "仅部分边缘可见，暂时保留整图，请手动确认四角。")
        return fallback
    if len(sides) == 2 and (set(sides) in ({"top", "bottom"}, {"left", "right"})):
        return CornerDetection(None, "仅部分边缘可见，暂时保留整图，请手动确认四角。")
    partial = len(sides) < 4
    top, bottom = sides.get("top", (0.0, 0.0)), sides.get("bottom", (0.0, height - 1.0))
    left, right = sides.get("left", (0.0, 0.0)), sides.get("right", (0.0, width - 1.0))

    def intersect(horizontal, vertical):
        a, b = horizontal
        c, d = vertical
        denominator = 1.0 - a * c
        if abs(denominator) < 0.5:
            return None
        x = (c * b + d) / denominator
        y = a * x + b
        return (min(width - 1.0, max(0.0, x)), min(height - 1.0, max(0.0, y)))

    corners = [intersect(top, left), intersect(top, right),
               intersect(bottom, right), intersect(bottom, left)]
    if any(point is None for point in corners):
        return fallback
    try:
        points = np.asarray(validate_corners(corners, (width, height)), dtype=np.float32)
    except ScanError:
        return fallback
    if abs(cv2.contourArea(points)) < gray.size * 0.70:
        return fallback
    original_width, original_height = original_size
    full_size = tuple((min(original_width - 1.0, max(0.0, (float(x) + 0.5) * original_width / width - 0.5)),
                       min(original_height - 1.0, max(0.0, (float(y) + 0.5) * original_height / height - 0.5)))
                      for x, y in points)
    # Keep missing sides on the exact full-resolution image boundary, rather
    # than half a downsampling pixel inside it.
    full_size = [list(point) for point in full_size]
    for index, (x, y) in enumerate(points):
        if x <= 0:
            full_size[index][0] = 0.0
        elif x >= width - 1:
            full_size[index][0] = original_width - 1.0
        if y <= 0:
            full_size[index][1] = 0.0
        elif y >= height - 1:
            full_size[index][1] = original_height - 1.0
    for side, indexes, axis, value in (("top", (0, 1), 1, 0.0),
                                        ("bottom", (2, 3), 1, original_height - 1.0),
                                        ("left", (0, 3), 0, 0.0),
                                        ("right", (1, 2), 0, original_width - 1.0)):
        if side not in sides:
            for index in indexes:
                full_size[index][axis] = value
    try:
        validated = tuple(validate_corners(full_size, original_size))
    except ScanError:
        return fallback
    message = ("仅部分边缘可见，沿照片边缘保留，需手动确认四角。" if partial else
               "已按可见纸边给出四角近似，纸边贴近画面或有弯曲，请手动确认。")
    return CornerDetection(validated, message)


def detect_document_corners(image: Image.Image) -> CornerDetection:
    """Suggest a complete paper boundary, conservatively, without OCR.

    Analysis is limited to a 1500-pixel longest side. Evidence is required for
    four visible edges and brighter paper on their inside. A separate near-frame
    fallback uses long surface-boundary segments and retains missing sides at the
    photograph boundary. Multiple plausible sheets fall back to manual input.
    Original-sized pixels and existing page settings are never changed.
    """
    fallback = CornerDetection(None, "未找到可靠的纸张边缘，请手动调整四角。")
    if not isinstance(image, Image.Image):
        raise ScanError("没有可识别的图片，请先导入照片。")
    width, height = _check_size(image.size)
    if min(width, height) < 64:
        return CornerDetection(None, "图片较小，无法可靠识别纸张边缘，请手动调整四角。")
    scale = min(1.0, 1500.0 / max(width, height))
    thumbnail_size = (max(2, round(width * scale)), max(2, round(height * scale)))
    try:
        with image.resize(thumbnail_size, Image.Resampling.LANCZOS) as small:
            with _fresh_rgb(small) as rgb:
                pixels = np.asarray(rgb)
                gray = cv2.cvtColor(pixels, cv2.COLOR_RGB2GRAY)
                saturation = pixels.max(axis=2).astype(np.int16) - pixels.min(axis=2)
        if float(np.std(gray)) < 3.0:
            return fallback
        smooth = cv2.GaussianBlur(gray, (5, 5), 0)
        weak_edges = cv2.Canny(smooth, 12, 40)
        strong_edges = cv2.Canny(smooth, 35, 105)
        edge_distance = cv2.distanceTransform((weak_edges == 0).astype(np.uint8), cv2.DIST_L2, 3)
        close_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3))
        masks = [cv2.morphologyEx(weak_edges, cv2.MORPH_CLOSE, close_kernel),
                 cv2.morphologyEx(strong_edges, cv2.MORPH_CLOSE, close_kernel)]
        _, otsu = cv2.threshold(smooth, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
        masks.append(otsu)
        for percentile in (55, 78):
            level = max(40.0, float(np.percentile(smooth, percentile)) - 8.0)
            masks.append(cv2.threshold(smooth, level, 255, cv2.THRESH_BINARY)[1])
        light_level = max(90.0, float(np.percentile(smooth, 65)) - 25.0)
        masks.append(np.where((smooth > light_level) & (saturation < 65), 255, 0).astype(np.uint8))

        minimum_area = gray.size * 0.14
        raw_candidates: list[np.ndarray] = []
        for mask in masks:
            contours, _ = cv2.findContours(mask, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
            contours = sorted(contours, key=cv2.contourArea, reverse=True)[:60]
            for contour in contours:
                if abs(cv2.contourArea(contour)) < minimum_area:
                    continue
                for outline in (contour, cv2.convexHull(contour)):
                    perimeter = cv2.arcLength(outline, True)
                    for epsilon in (0.012, 0.022, 0.04):
                        polygon = cv2.approxPolyDP(outline, perimeter * epsilon, True)
                        if len(polygon) != 4 or not cv2.isContourConvex(polygon):
                            continue
                        points = _ordered_quad(polygon)
                        # Repeated contours from Canny's inner/outer strokes and
                        # different thresholds need not be scored repeatedly.
                        if any(float(np.linalg.norm(points - old, axis=1).mean()) < 3.0
                               for old in raw_candidates):
                            continue
                        raw_candidates.append(points)
        ranked = []
        for points in raw_candidates:
            evaluated = _paper_candidate_score(points, smooth, edge_distance)
            if evaluated is not None:
                ranked.append((evaluated[0], evaluated[1], points))
        ranked.sort(key=lambda item: item[0], reverse=True)
        distinct = []
        for candidate in ranked:
            if any(_quad_overlap(candidate[2], old[2]) > 0.82 for old in distinct):
                continue
            distinct.append(candidate)
        if not distinct:
            return _detect_near_frame_document(smooth, (width, height))
        best_score, best_fraction, best = distinct[0]
        if best_score < 0.67:
            return _detect_near_frame_document(smooth, (width, height))
        for other_score, other_fraction, other in distinct[1:]:
            overlap = _quad_overlap(best, other)
            if ((other_score >= best_score * 0.85 and other_fraction >= best_fraction * 0.35)
                    or (overlap < 0.35 and other_score >= 0.70)):
                return CornerDetection(None, "检测到多个可能的纸张区域，请手动选择并调整四角。")
        # Resize uses pixel-centre alignment. Map back on each axis separately
        # because rounding the thumbnail dimensions can change its aspect ratio.
        x_scale, y_scale = width / thumbnail_size[0], height / thumbnail_size[1]
        full_size = tuple((min(width - 1.0, max(0.0, (float(x) + 0.5) * x_scale - 0.5)),
                           min(height - 1.0, max(0.0, (float(y) + 0.5) * y_scale - 0.5)))
                          for x, y in best)
        try:
            validated = tuple(validate_corners(full_size, (width, height)))
        except ScanError:
            return fallback
        return CornerDetection(validated, "已找到纸张边缘，请检查四角，必要时手动调整。")
    except MemoryError:
        raise ScanError("可用内存不足，请缩小图片后再识别纸张边缘。") from None
    except cv2.error as exc:
        if "memory" in str(exc).lower() or "allocat" in str(exc).lower():
            raise ScanError("可用内存不足，请缩小图片后再识别纸张边缘。") from None
        return fallback
    except (OSError, ValueError):
        raise ScanError("图片无法读取，请重新导入照片。") from None


def _check_size(size) -> tuple[int, int]:
    try:
        width, height = size
        if (isinstance(width, bool) or isinstance(height, bool)
                or not isinstance(width, numbers.Integral)
                or not isinstance(height, numbers.Integral)):
            raise ValueError
        width, height = int(width), int(height)
    except (TypeError, ValueError):
        raise ScanError("图片尺寸无效。") from None
    if width < 2 or height < 2:
        raise ScanError("图片太小，宽和高至少需要 2 个像素。")
    if width > MAX_SIDE or height > MAX_SIDE or width * height > MAX_PIXELS:
        raise ScanError(f"图片或拉正后的页面过大：最多 {MAX_PIXELS // 10_000} 万像素，单边不超过 {MAX_SIDE} 像素。")
    return width, height


def _local_path(value) -> Path:
    try:
        path = Path(value).expanduser()
        if str(path).startswith(("\\\\", "//")):
            raise ScanError("请选择本机磁盘上的文件。")
        resolved = path.resolve()
        if str(resolved).startswith(("\\\\", "//")):
            raise ScanError("请选择本机磁盘上的文件。")
        # Keep the lexical final component: opening with "xb" must reject an
        # existing symlink too, including a dangling link, rather than following
        # its resolved target and creating a different file.
        return path.absolute()
    except (TypeError, ValueError, OSError):
        raise ScanError("文件路径无效，请重新选择本机文件。") from None


def _fresh_rgb(image: Image.Image) -> Image.Image:
    """Copy pixels onto white, without copying EXIF, ICC or other metadata."""
    result = Image.new("RGB", image.size, "white")
    if "A" in image.getbands() or "transparency" in image.info:
        with image.convert("RGBA") as rgba:
            with rgba.getchannel("A") as alpha:
                result.paste(rgba, (0, 0), alpha)
    elif image.mode == "RGB":
        result.paste(image)
    else:
        with image.convert("RGB") as rgb:
            result.paste(rgb)
    return result


def _select_scan_primary(image: Image.Image) -> None:
    """Accept an Apple HDR JPEG's primary photo, never discard independent pages."""
    if image.format != "MPO":
        if getattr(image, "n_frames", 1) != 1:
            raise ScanError("不支持多帧图片，请先拆成单张图片。")
        return
    entries = getattr(image, "mpinfo", {}).get(0xB002, [])
    is_hdr_photo = False
    if (getattr(image, "n_frames", 1) == 2 and len(entries) == 2
            and entries[0].get("Attribute", {}).get("MPType") == "Baseline MP Primary Image"):
        try:
            # Pillow retains info keys missing from the next MPO frame. Only
            # the auxiliary frame's own XMP may identify it as a gain map.
            image.info.pop("xmp", None)
            image.seek(1)
            _check_size(image.size)
            xmp = image.info.get("xmp", b"")
            if xmp:
                root = ElementTree.fromstring(xmp)
                tag = "{http://ns.apple.com/pixeldatainfo/1.0/}AuxiliaryImageType"
                marker = "urn:com:apple:photo:2020:aux:hdrgainmap"
                is_hdr_photo = any(
                    (node.tag == tag and (node.text or "").strip() == marker)
                    or node.get(tag) == marker for node in root.iter())
        except ElementTree.ParseError:
            pass
        finally:
            image.info.pop("xmp", None)
            image.seek(0)
    if not is_hdr_photo:
        raise ScanError("这张 JPG 含多张图片，无法确认为单张 HDR 照片，请先拆成单张图片。")


def _read_scan_snapshot(path, expected_digest: str | None = None) -> tuple[Image.Image, str]:
    """Hash and decode the same bounded, immutable byte snapshot."""
    source = _local_path(path)
    if source.suffix.lower() not in _INPUT_SUFFIXES:
        raise ScanError("扫描工具只支持 JPG、JPEG 和 PNG 图片。")
    try:
        if not source.is_file():
            raise ScanError("图片不存在或不是普通文件，请重新选择。")
        if source.stat().st_size > MAX_FILE_BYTES:
            raise ScanError("图片文件超过 256 MiB，请先缩小文件后再处理。")
        with source.open("rb") as stream:
            raw = stream.read(MAX_FILE_BYTES + 1)
        if len(raw) > MAX_FILE_BYTES:
            raise ScanError("图片文件超过 256 MiB，请先缩小文件后再处理。")
        digest = hashlib.sha256(raw).hexdigest()
        if expected_digest is not None and digest != expected_digest:
            raise ScanError("原始照片已变化，请重新导入该照片并检查四角后再导出。")
        # Our explicit 120 MP check runs before decoding. Keep Pillow's hard
        # bomb limit, but don't warn for photos within this scanner's budget.
        with warnings.catch_warnings(), io.BytesIO(raw) as stream:
            warnings.simplefilter("ignore", Image.DecompressionBombWarning)
            del raw
            with Image.open(stream) as original:
                if original.format not in {"JPEG", "PNG", "MPO"}:
                    raise ScanError("文件内容不是有效的 JPEG 或 PNG 图片。")
                _check_size(original.size)
                _select_scan_primary(original)
                ImageOps.exif_transpose(original, in_place=True)
                _check_size(original.size)
                return _fresh_rgb(original), digest
    except ScanError:
        raise
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        raise ScanError("图片无法读取，可能已损坏或格式不受支持。") from None
    except MemoryError:
        raise ScanError("可用内存不足，请缩小图片后再处理。") from None


def load_scan_image(path) -> Image.Image:
    """Load one local JPEG/PNG, apply EXIF orientation and return clean RGB."""
    return _read_scan_snapshot(path)[0]


def inspect_scan_source(path) -> ScanPageSpec:
    """Inspect a local photo and bind default settings to its exact contents."""
    source = _local_path(path)
    image, digest = _read_scan_snapshot(source)
    with image:
        return ScanPageSpec(source, digest, image.size,
                            tuple(default_corners(*image.size)))


def _check_page_identity(spec: ScanPageSpec) -> None:
    if not isinstance(spec, ScanPageSpec):
        raise ScanError("扫描页设置无效，请重新导入照片。")
    if (not isinstance(spec.source_digest, str) or len(spec.source_digest) != 64
            or any(char not in "0123456789abcdef" for char in spec.source_digest)):
        raise ScanError("扫描页缺少有效的原图校验信息，请重新导入照片。")
    _check_size(spec.source_size)
    if (isinstance(spec.rotation, bool) or not isinstance(spec.rotation, numbers.Integral)
            or spec.rotation not in (0, 1, 2, 3)):
        raise ScanError("页面旋转设置无效，请使用 90 度旋转按钮重新设置。")


def load_scan_page(spec: ScanPageSpec) -> Image.Image:
    """Verify the original bytes, then load and apply clockwise quarter-turns."""
    _check_page_identity(spec)
    image, _ = _read_scan_snapshot(spec.source_path, spec.source_digest)
    if image.size != tuple(spec.source_size):
        image.close()
        raise ScanError("原图尺寸与导入记录不一致，请重新导入照片。")
    if not spec.rotation:
        return image
    rotations = {1: Image.Transpose.ROTATE_270, 2: Image.Transpose.ROTATE_180,
                 3: Image.Transpose.ROTATE_90}
    try:
        return image.transpose(rotations[int(spec.rotation)])
    except MemoryError:
        raise ScanError("可用内存不足，请缩小图片后再旋转。") from None
    finally:
        image.close()


def default_corners(width: int, height: int) -> list[tuple[float, float]]:
    """Return the complete image boundary, without trimming any pixels."""
    width, height = _check_size((width, height))
    return [(0.0, 0.0), (float(width - 1), 0.0),
            (float(width - 1), float(height - 1)), (0.0, float(height - 1))]


def validate_corners(corners, size) -> list[tuple[float, float]]:
    """Validate a convex, clockwise quadrilateral; return float coordinates."""
    width, height = _check_size(size)
    try:
        if len(corners) != 4:
            raise ValueError
        points = []
        for point in corners:
            if len(point) != 2:
                raise ValueError
            x, y = point
            if (isinstance(x, bool) or isinstance(y, bool)
                    or not isinstance(x, numbers.Real)
                    or not isinstance(y, numbers.Real)):
                raise ValueError
            x, y = float(x), float(y)
            if not math.isfinite(x) or not math.isfinite(y):
                raise ValueError
            points.append((x, y))
    except (TypeError, ValueError, OverflowError):
        raise ScanError("请依次指定左上、右上、右下、左下四个有效角点。") from None
    if any(not (0 <= x <= width - 1 and 0 <= y <= height - 1) for x, y in points):
        raise ScanError("四个角点必须全部位于图片内。")
    edges = [(points[(i + 1) % 4][0] - points[i][0],
              points[(i + 1) % 4][1] - points[i][1]) for i in range(4)]
    lengths = [math.hypot(dx, dy) for dx, dy in edges]
    if min(lengths) < MIN_EDGE:
        raise ScanError("选取的纸张区域太小，每条边至少需要 16 个像素。")
    # All positive turns enforce convexity and exclude crossed/reversed corners.
    crosses = [edges[i][0] * edges[(i + 1) % 4][1]
               - edges[i][1] * edges[(i + 1) % 4][0] for i in range(4)]
    if any(cross <= 1e-6 for cross in crosses):
        raise ScanError("角点顺序有误或边线交叉，请按左上、右上、右下、左下围住纸张。")
    area = sum(points[i][0] * points[(i + 1) % 4][1]
               - points[(i + 1) % 4][0] * points[i][1] for i in range(4)) / 2
    # Reject extremely thin/near-collinear regions even when all turns agree.
    if area < MIN_EDGE * MIN_EDGE or area / max(lengths) < MIN_EDGE:
        raise ScanError("选取的区域过窄或接近一条直线，请重新调整四角。")
    return points


def _whiten_background(pixels: np.ndarray, strength: float) -> None:
    """Estimate low-frequency illumination on a thumbnail, modify RGB in place.

    A single gain for all channels retains coloured stamps. The original-sized
    image is never converted into a full floating-point RGB buffer; strips are
    bounded to about 500,000 pixels each.
    """
    height, width = pixels.shape[:2]
    scale = min(1.0, 1200.0 / max(width, height))
    thumb = cv2.resize(pixels, (max(1, round(width * scale)),
                               max(1, round(height * scale))), interpolation=cv2.INTER_AREA)
    light = thumb.max(axis=2)
    del thumb
    kernel_size = max(3, min(61, round(min(light.shape) * 0.045) | 1))
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (kernel_size, kernel_size))
    light = cv2.morphologyEx(light, cv2.MORPH_CLOSE, kernel, borderType=cv2.BORDER_REPLICATE)
    paper_level = float(np.percentile(light, 85))
    if paper_level < 48:
        # Almost entirely dark pages provide no reliable paper illumination.
        # Preserve their content instead of normalizing it into white.
        return
    # Closing removes narrow glyphs, but broad dark stamps/filled shapes remain.
    # They are not evidence that the paper beneath them is equally dark. Use the
    # bright paper estimate there before smoothing the illumination field.
    light[light < max(48.0, paper_level * 0.55)] = round(paper_level)
    light = cv2.GaussianBlur(light, (0, 0), max(1.0, kernel_size / 6),
                             borderType=cv2.BORDER_REPLICATE)
    background = cv2.resize(light, (width, height), interpolation=cv2.INTER_LINEAR)
    # At the normal 70 setting, estimated paper is close to white; lower values
    # progressively retain the photographed lighting. Zero skips this function.
    blend = 1.0 - (1.0 - strength / 100.0) ** 3
    strip_height = max(1, min(256, 500_000 // width))
    for top in range(0, height, strip_height):
        bottom = min(height, top + strip_height)
        illumination = background[top:bottom].astype(np.float32)
        np.maximum(illumination, 32.0, out=illumination)
        gain = 1.0 + (255.0 / illumination - 1.0) * blend
        strip = pixels[top:bottom].astype(np.float32)
        strip *= gain[:, :, None]
        np.clip(strip, 0.0, 255.0, out=strip)
        pixels[top:bottom] = np.rint(strip).astype(np.uint8)


def scan_image(image: Image.Image, corners, mode: str = "color", strength: float = 70, *,
               frame: CropFrame | None = None, preview_source=None) -> Image.Image:
    """Rectify selected corners and return a full-resolution clean RGB image.

    Modes: color / gray / bw. Strength is 0..100; zero only rectifies and applies
    the requested colour mode. A locked frame bypasses the perspective warp.
    """
    if not isinstance(image, Image.Image):
        raise ScanError("没有可处理的图片，请先导入照片。")
    if not isinstance(mode, str) or mode not in {"color", "gray", "bw"}:
        raise ScanError("扫描模式应为彩色、灰度或黑白。")
    if (isinstance(strength, bool) or not isinstance(strength, numbers.Real)
            or not math.isfinite(float(strength)) or not 0 <= strength <= 100):
        raise ScanError("白底增强强度必须介于 0 和 100 之间。")
    try:
        if frame is not None:
            # One common scale for both axes. No perspective or padding is
            # applied to the locked selection, even for non-integer edges.
            original = preview_source or image.size
            frame.check(original)
            w, h = frame.target
            scale = min(1.0, 2400 / max(w, h)) if preview_source else 1.0
            width, height = max(2, round(w * scale)), max(2, round(h * scale))
            sx, sy = image.width / original[0], image.height / original[1]
            l, t, r, b = frame.box
            l, t, r, b = l*sx, t*sy, min(image.width, r*sx), min(image.height, b*sy)
            # Restrict the resampling filter to the selection, so neighbours
            # outside an integer crop cannot bleed into an exported edge.
            x, y = math.floor(l), math.floor(t)
            with image.crop((x, y, math.ceil(r), math.ceil(b))) as region:
                with region.resize((width, height), Image.Resampling.LANCZOS,
                                   box=(l-x, t-y, r-x, b-y)) as fitted:
                    if fitted.mode == "RGB":
                        pixels = np.array(fitted)
                    else:
                        with _fresh_rgb(fitted) as rgb:
                            pixels = np.array(rgb)
        else:
            points = validate_corners(corners, image.size)
            edge = lambda a, b: math.dist(points[a], points[b])
            width = round(max(edge(0, 1), edge(3, 2))) + 1
            height = round(max(edge(0, 3), edge(1, 2))) + 1
            _check_size((width, height))
            destination = np.array(default_corners(width, height), dtype=np.float32)
            transform = cv2.getPerspectiveTransform(np.array(points, dtype=np.float32), destination)
            with _fresh_rgb(image) as rgb:
                pixels = cv2.warpPerspective(np.asarray(rgb), transform, (width, height),
                                             flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)
        if strength:
            _whiten_background(pixels, float(strength))
        if mode != "color":
            gray = cv2.cvtColor(pixels, cv2.COLOR_RGB2GRAY)
            del pixels
            if mode == "bw":
                block_size = min(151, max(15, round(min(width, height) / 40) | 1))
                block_size = min(block_size, (min(width, height) - 1) | 1)
                binary = cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
                                               cv2.THRESH_BINARY, block_size, 5)
                global_threshold, _ = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
                # Local thresholds alone turn the interior of solid dark shapes
                # white. Keep deep ink using a capped global threshold; the cap
                # avoids turning small variations in near-white paper into ink.
                binary[gray <= max(64.0, min(160.0, global_threshold))] = 0
                gray = binary
            pixels = cv2.cvtColor(gray, cv2.COLOR_GRAY2RGB)
        return Image.fromarray(pixels)
    except ScanError:
        raise
    except MemoryError:
        raise ScanError("可用内存不足，请缩小图片后再处理。") from None
    except (cv2.error, OSError, ValueError):
        raise ScanError("照片处理失败，请检查四角位置或缩小图片后重试。") from None


def export_scan(image: Image.Image, destination, source_path=None) -> Path:
    """Exclusively create a PNG/JPEG/image-only PDF; never overwrite a file."""
    if not isinstance(image, Image.Image):
        raise ScanError("没有可导出的扫描结果，请先生成预览。")
    _check_size(image.size)
    path = _local_path(destination)
    if path.suffix.lower() not in _OUTPUT_SUFFIXES:
        raise ScanError("导出格式仅支持 PNG、JPG、JPEG 或 PDF。")
    if source_path is not None and path.resolve() == _local_path(source_path).resolve():
        raise ScanError("不能覆盖原始照片，请选择新的文件名。")
    if not path.parent.is_dir():
        raise ScanError("导出文件夹不存在，请选择已有的本机文件夹。")
    created_identity = None
    try:
        # Reserve before encoding. Existing files, directories and symlinks are
        # all rejected; no prior existence check is used as overwrite protection.
        with path.open("xb") as stream:
            stat = os.fstat(stream.fileno())
            created_identity = (stat.st_dev, stat.st_ino)
            with _fresh_rgb(image) as clean:
                suffix = path.suffix.lower()
                if suffix == ".png":
                    clean.save(stream, format="PNG", dpi=(PDF_DPI, PDF_DPI))
                elif suffix in {".jpg", ".jpeg"}:
                    clean.save(stream, format="JPEG", quality=95, subsampling=0,
                               dpi=(PDF_DPI, PDF_DPI))
                else:
                    import pymupdf
                    with io.BytesIO() as buffer:
                        clean.save(buffer, format="PNG")
                        with pymupdf.open() as document:
                            page = document.new_page(width=clean.width * 72 / PDF_DPI,
                                                     height=clean.height * 72 / PDF_DPI)
                            page.insert_image(page.rect, stream=buffer.getvalue())
                            document.set_metadata({})
                            # Saving to a named file object can reopen/replace it
                            # in PyMuPDF; bytes preserve exclusive ownership here.
                            stream.write(document.tobytes(garbage=4, deflate=True))
            stream.flush()
            os.fsync(stream.fileno())
        return path
    except Exception as exc:
        if created_identity is not None:
            try:
                stat = path.lstat()
                if (stat.st_dev, stat.st_ino) == created_identity:
                    path.unlink()
            except OSError:
                pass
        if isinstance(exc, FileExistsError):
            raise ScanError("该文件已经存在。为保护现有文件，请使用新的文件名。") from None
        if isinstance(exc, ScanError):
            raise
        if isinstance(exc, MemoryError):
            raise ScanError("导出时内存不足，请缩小图片后重试。") from None
        raise ScanError("扫描件导出失败，请检查文件夹权限和可用磁盘空间。") from None


class _ReservedPdfStream:
    """A nameless, bounded stream so PyMuPDF cannot reopen the output path."""

    def __init__(self, stream):
        self._stream = stream
        self.limit_exceeded = False

    def write(self, data):
        if self._stream.tell() + len(data) > MAX_SCAN_PDF_BYTES:
            self.limit_exceeded = True
            raise ScanError("PDF 超过本工具的输出大小限制，请拆分为较小批次。")
        return self._stream.write(data)

    def seek(self, offset, whence=0):
        return self._stream.seek(offset, whence)

    def tell(self):
        return self._stream.tell()

    def truncate(self):
        return self._stream.truncate()
