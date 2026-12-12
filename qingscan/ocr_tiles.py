"""Bounded OCR crops. Match text only where its physical boxes also overlap."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from math import ceil

from PIL import Image, ImageChops
from PySide6.QtCore import QRectF


# Keep native pixels within RapidOCR's detector budget. Adjacent crops share
# exactly OVERLAP pixels, including the last row/column on uneven dimensions.
TILE = 1536
OVERLAP = 320


def _spans(length):
    count = max(1, ceil((length - OVERLAP) / (TILE - OVERLAP)))
    if count == 1:
        return [(0, length)]
    cuts = [round((length - OVERLAP) * i / count) for i in range(count+1)]
    return [(start, end + OVERLAP) for start, end in zip(cuts, cuts[1:])]


@dataclass(slots=True)
class Hit:
    box: QRectF
    text: str
    score: float
    tile: tuple = ()
    edges: str = ""
    review: bool = False


def detections(result, tile=(), size=()):
    """Lift each detection into source space *before* rebuilding table rows."""
    if not getattr(result, "txts", None):
        return
    for text, points, score in zip(result.txts, result.boxes, result.scores, strict=True):
        if not text.strip():
            continue
        x, y = points.min(axis=0)
        right, bottom = points.max(axis=0)
        rect = QRectF(float(x), float(y), float(right-x), float(bottom-y))
        hit = Hit(rect, text.strip(), float(score), tile)
        if tile:
            x0, y0, x1, y1 = tile
            rect.translate(x0, y0)
            margin = max(10, min(64, rect.height() * 0.65))
            if x0 > 0 and rect.left()-x0 <= margin:
                hit.edges += "L"
            if y0 > 0 and rect.top()-y0 <= margin:
                hit.edges += "T"
            if x1 < size[0] and x1-rect.right() <= margin:
                hit.edges += "R"
            if y1 < size[1] and y1-rect.bottom() <= margin:
                hit.edges += "B"
        yield hit


def _covers(best, other):
    """Reject adjacent lines and columns, even if they have the same words."""
    if best.tile == other.tile:
        return False
    a, b = best.box, other.box
    common = a.intersected(b)
    if common.isEmpty():
        return False
    if common.height() < 0.7 * min(a.height(), b.height()):
        return False
    if abs(a.center().y()-b.center().y()) > 0.46 * max(a.height(), b.height()):
        return False
    if other.edges and not best.edges:
        # A complete observation can replace a cut fragment only if the latter
        # is wholly covered apart from small detection jitter.
        pad = max(5, 0.3*a.height())
        if (common.width() >= 0.78*b.width() and common.height() >= 0.7*b.height()
                and a.adjusted(-pad, -pad, pad, pad).contains(b)):
            return True
    return (common.width() >= 0.85 * max(a.width(), b.width())
            and common.height() >= 0.65 * max(a.height(), b.height()))


def _merge(hits):
    retained = []
    bands = defaultdict(list)
    # Prefer whole readings to clipped ones. Vertical indexing keeps dense
    # tabular pages from comparing every detection to every other detection.
    for item in sorted(hits, key=lambda h: (not h.edges, h.score, h.box.width()), reverse=True):
        row = int(item.box.center().y() // 96)
        old = next((h for h in bands[row] if _covers(h, item)), None)
        if old is None:
            retained.append(item)
            for band in range(int(item.box.top()//96)-1, int(item.box.bottom()//96)+2):
                bands[band].append(item)
        else:
            kept = "".join(old.text.split())
            dropped = "".join(item.text.split())
            if kept != dropped and not (item.edges and dropped in kept):
                old.review = True
    return retained


def _recheck_tile(item, size):
    # Move a shared boundary to the centre. Rows near one another share a
    # recheck, rather than running a full new inference per detected word.
    x0, y0, x1, y1 = item.tile
    cx = round(item.box.center().x() / 768) * 768
    cy = round(item.box.center().y() / 768) * 768
    if "R" in item.edges:
        cx = x1 - OVERLAP//2
    elif "L" in item.edges:
        cx = x0 + OVERLAP//2
    if "B" in item.edges:
        cy = y1 - OVERLAP//2
    elif "T" in item.edges:
        cy = y0 + OVERLAP//2
    width, height = min(size[0], 2200), min(size[1], 1320)
    x = min(size[0]-width, max(0, cx-width//2))
    y = min(size[1]-height, max(0, cy-height//2))
    return x, y, x+width, y+height


def _join(left, right):
    """A very long line can exceed the recheck crop. Require an exact shared
    substring of plausible physical length. Never guess a missing character."""
    if "R" not in left.edges or "L" not in right.edges:
        return None
    a, b = left.box, right.box
    width = a.right()-b.left()
    if a.left() >= b.left() or a.right() >= b.right() or width <= 0:
        return None
    expected = width * (len(left.text)/a.width() + len(right.text)/b.width()) / 2
    low = max(3, int(0.65 * expected))
    high = min(len(left.text)-1, len(right.text)-1, ceil(1.45 * expected))
    matches = [n for n in range(low, high+1) if left.text[-n:] == right.text[:n]]
    if len(matches) != 1:
        return None
    return Hit(a.united(b), left.text + right.text[matches[0]:], min(left.score, right.score),
               edges=left.edges.replace("R", "") + right.edges.replace("L", ""), review=True)


def lines(hits):
    """Read top to bottom and join adjacent fields on a baseline with tabs."""
    rows = []
    for item in sorted(hits, key=lambda p: p.box.center().y()):
        if rows:
            anchor = rows[-1][0].box
            box = item.box
            height = min(anchor.height(), box.height())
            if (abs(anchor.center().y() - box.center().y()) < 0.4 * height
                    and max(anchor.height(), box.height()) < 1.7 * height
                    and (item.tile or not any(box.intersects(other.box) for other in rows[-1]))):
                rows[-1].append(item)
                continue
        rows.append([item])
    for row in rows:
        fields = []
        for part in sorted(row, key=lambda hit: hit.box.left()):
            if fields and fields[-1].box.intersects(part.box):
                joined = _join(fields[-1], part)
                if joined:
                    fields[-1] = joined
                    continue
                # Leave both readings visible when a seam cannot be resolved.
                fields[-1].review = part.review = True
            fields.append(part)
        region = QRectF()
        for part in fields:
            region = region.united(part.box)
        yield ("\t".join(p.text for p in fields), region, min(p.score for p in fields),
               any(p.review or p.edges for p in fields))


def read_tiles(engine, image, progress, cancelled):
    """Hold the decoded source and one crop at a time. Never commit a partial page."""
    tiles = [(x, y, r, b) for y, b in _spans(image.height) for x, r in _spans(image.width)]

    def read(tile):
        with image.crop(tile) as crop:
            # A constant-colour rectangle provably contains no visible writing.
            if crop.mode == "RGB" and all(a == b for a, b in crop.getextrema()):
                return []
            hits = list(detections(engine(crop), tile, image.size))
            if hits or cancelled() or crop.mode != "RGB":
                return hits
            # A tiny footer in a mostly empty tile can disappear during
            # detection. Retry with only *exactly uniform* margins removed.
            with Image.new("RGB", crop.size, crop.getpixel((0, 0))) as background:
                with ImageChops.difference(crop, background) as delta:
                    bounds = delta.getbbox()
            if not bounds:
                return []
            x, y, r, b = bounds
            region = (max(0, x-96), max(0, y-96), min(crop.width, r+96), min(crop.height, b+96))
            if region == (0, 0, crop.width, crop.height):
                return []
            origin = tuple(value + tile[i % 2] for i, value in enumerate(region))
            with crop.crop(region) as focus:
                return list(detections(engine(focus), origin, image.size))

    hits = []
    for i, tile in enumerate(tiles, 1):
        if cancelled():
            return None
        progress(f"大图分块识别   ·   第 {i} / {len(tiles)} 块")
        hits.extend(read(tile))
    if cancelled():
        return None
    unique = _merge(hits)
    checks = defaultdict(list)
    for hit in unique:
        if hit.edges:
            checks[_recheck_tile(hit, image.size)].append(hit)
    extra = []
    for i, (tile, fragments) in enumerate(checks.items(), 1):
        if cancelled():
            return None
        progress(f"复查跨块文字   ·   第 {i} / {len(checks)} 处")
        for result in read(tile):
            if not result.edges and any(_covers(result, part) for part in fragments):
                extra.append(result)
    if cancelled():
        return None
    return (_merge(unique + extra) if extra else unique), len(tiles)
