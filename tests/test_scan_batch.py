"""Batch PDF order, per-page settings and all-or-nothing output checks."""
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw
import pymupdf

from qingscan.output import export_pages
from qingscan.photos import render_scan_page
from qingscan.scanning import (
    MAX_SCAN_PAGES, ScanError, default_corners,
    inspect_scan_source, load_scan_page,
)


class BatchScanTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='batch-checks-')
        self.root = Path(self.temp.name)
        self.red = self.make_photo('red.png', (200, 300), (210, 30, 35))
        self.blue = self.make_photo('blue.png', (240, 320), (30, 45, 215))

    def tearDown(self):
        self.temp.cleanup()

    def make_photo(self, name, size, color):
        path = self.root / name
        with Image.new('RGB', size, color) as image:
            ImageDraw.Draw(image).rectangle((10, 10, 25, 25), fill='white')
            image.save(path)
        return replace(inspect_scan_source(path), strength=0)

    def test_order_and_page_specific_rotation_and_color_mode(self):
        rotated = replace(self.red, rotation=1, corners=tuple(default_corners(300, 200)))
        output = self.root / 'ordered.pdf'
        messages = []
        export_pages([self.blue, rotated], output, progress=messages.append)
        with pymupdf.open(output) as document:
            self.assertEqual(len(document), 2)
            self.assertLess(document[0].rect.width, document[0].rect.height)
            self.assertGreater(document[1].rect.width, document[1].rect.height)
            for page, dominant in ((document[0], 2), (document[1], 0)):
                self.assertEqual(page.get_text(), '')
                self.assertEqual(len(page.get_images()), 1)
                pixmap = page.get_pixmap()
                pixel = pixmap.pixel(pixmap.width // 2, pixmap.height // 2)
                self.assertEqual(max(range(3), key=lambda i: pixel[i]), dominant)
                self.assertGreater(pixel[dominant], 180)
            self.assertEqual(document.embfile_count(), 0)
        self.assertTrue(messages)
        with render_scan_page(replace(self.blue, mode='gray')) as result:
            r, g, b = result.getpixel((80, 80))
            self.assertEqual(r, g)
            self.assertEqual(g, b)
        self.assertEqual(self.blue.mode, 'color')
        with load_scan_page(rotated) as result:
            self.assertEqual(result.size, (300, 200))

    def test_physical_pages_gray_and_odd_binary_width_are_lossless(self):
        from qingscan.output import LOSSLESS, COMPACT
        odd = self.make_photo("奇数宽.png", (379, 525), (230, 230, 230))
        pages = [replace(odd, mode="bw"), replace(self.red, mode="gray")]
        for quality in (LOSSLESS, COMPACT):
            dest = self.root / (quality + ".pdf")
            export_pages(pages, dest, quality=quality)
            with pymupdf.open(dest) as doc:
                self.assertEqual(len(doc), 2)
                self.assertFalse(doc.is_repaired)
                for index, spec in enumerate(pages):
                    page = doc[index]
                    ref, = page.get_images()
                    self.assertEqual(ref[4], 1 if index == 0 else 8)
                    self.assertAlmostEqual(page.rect.width * 25.4 / 72, 210, places=3)
                    with render_scan_page(spec) as raster:
                        self.assertEqual(ref[2:4], raster.size)
                        if quality == LOSSLESS or index == 0:
                            with raster.convert("L") as gray:
                                self.assertEqual(pymupdf.Pixmap(doc, ref[0]).samples, gray.tobytes())

    def test_changed_source_aborts_entire_pdf(self):
        self.blue.source_path.write_bytes(self.red.source_path.read_bytes())
        destination = self.root / 'must-not-exist.pdf'
        with self.assertRaises(ScanError):
            export_pages([self.red, self.blue], destination)
        self.assertFalse(destination.exists())
        with self.assertRaises(ScanError):
            load_scan_page(self.blue)

    def test_missing_source_and_invalid_later_page_leave_no_partial_output(self):
        missing = self.root / 'missing.pdf'
        self.blue.source_path.unlink()
        with self.assertRaises(ScanError):
            export_pages([self.red, self.blue], missing)
        self.assertFalse(missing.exists())
        bad = replace(self.red, corners=((0, 0), (199, 299), (199, 0), (0, 299)))
        destination = self.root / 'invalid.pdf'
        with self.assertRaises(ScanError):
            export_pages([self.red, bad], destination)
        self.assertFalse(destination.exists())

    def test_limits_no_overwrite_and_source_bytes_unchanged(self):
        destination = self.root / 'existing.pdf'
        destination.write_bytes(b'existing user file')
        originals = {spec.source_path: spec.source_path.read_bytes() for spec in (self.red, self.blue)}
        with self.assertRaises(ScanError):
            export_pages([self.red, self.blue], destination)
        self.assertEqual(destination.read_bytes(), b'existing user file')
        for pages in ([], [self.red] * (MAX_SCAN_PAGES + 1)):
            new_path = self.root / 'invalid-size.pdf'
            with self.assertRaises(ScanError):
                export_pages(pages, new_path)
            self.assertFalse(new_path.exists())
        for path, data in originals.items():
            self.assertEqual(path.read_bytes(), data)

    def test_pdf_stream_size_limit_removes_partial_output(self):
        destination = self.root / 'oversized.pdf'
        with patch('qingscan.scanning.MAX_SCAN_PDF_BYTES', 100):
            with self.assertRaises(ScanError):
                export_pages([self.red, self.blue], destination)
        self.assertFalse(destination.exists())


if __name__ == '__main__':
    unittest.main()
