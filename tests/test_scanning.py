"""Offline scanner checks; run with .venv/Scripts/python.exe -B -m unittest discover -s tests.

Fixtures are synthetic and isolated in temporary directories.
"""
from pathlib import Path
import tempfile
import unittest

import cv2
import numpy as np
from PIL import Image, ImageDraw
import pymupdf

from qingscan.scanning import (
    ScanError, default_corners, export_scan, load_scan_image, scan_image,
    validate_corners,
)


class ScannerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='checks-')
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_full_frame_keeps_every_pixel_without_enhancement(self):
        pixels = np.random.default_rng(18).integers(0, 256, (100, 150, 3), dtype=np.uint8)
        source = Image.fromarray(pixels)
        result = scan_image(source, default_corners(*source.size), strength=0)
        self.assertEqual(result.size, source.size)
        np.testing.assert_array_equal(np.asarray(result), pixels)

    def test_perspective_preserves_reading_order_and_colored_marks(self):
        page = Image.new('RGB', (400, 600), 'white')
        draw = ImageDraw.Draw(page)
        colors = [(220, 15, 15), (15, 160, 15), (15, 15, 220), (170, 15, 170)]
        centers = [(60, 90), (340, 90), (340, 510), (60, 510)]
        for (x, y), color in zip(centers, colors):
            draw.rectangle((x-18, y-18, x+18, y+18), fill=color)
        corners = [(110, 45), (535, 100), (475, 735), (35, 650)]
        transform = cv2.getPerspectiveTransform(np.float32(default_corners(*page.size)), np.float32(corners))
        photo = Image.fromarray(cv2.warpPerspective(np.array(page), transform, (600, 800), borderValue=(40, 50, 60)))
        result = scan_image(photo, corners, strength=0)
        pixels = np.asarray(result)
        for (x, y), expected in zip(centers, colors):
            actual = pixels[round(y / 599 * (result.height-1)), round(x / 399 * (result.width-1))]
            np.testing.assert_allclose(actual, expected, atol=6)

    def test_white_background_retains_fine_dark_lines_and_red_stamp(self):
        background = np.tile(np.linspace(125, 235, 500).astype('uint8'), (700, 1))
        image = Image.fromarray(np.repeat(background[:, :, None], 3, axis=2))
        draw = ImageDraw.Draw(image)
        draw.line((60, 150, 440, 150), fill=(15, 15, 15), width=2)
        draw.rectangle((260, 300, 330, 360), fill=(150, 15, 15))
        result = np.asarray(scan_image(image, default_corners(*image.size), strength=90))
        self.assertGreater(float(result[40:90, 50:450].mean()), float(np.asarray(image)[40:90, 50:450].mean()) + 15)
        self.assertLess(float(result[150, 70:430].mean()), 100)
        stamp = result[330, 290].astype(float)
        self.assertGreater(stamp[0] - stamp[1], 60)
        self.assertGreater(stamp[0] - stamp[2], 60)

    def test_degenerate_or_crossed_corners_are_rejected(self):
        cases = [
            [(0, 0), (99, 99), (99, 0), (0, 99)],
            [(0, 0), (33, 33), (66, 66), (99, 99)],
            [(0, 0), (100, 0), (99, 99), (0, 99)],
            [(0, 0), (99, 0), (40, 20), (0, 99)],
            [(0, 0), (99, 0), (float('nan'), 99), (0, 99)],
        ]
        for corners in cases:
            with self.subTest(corners=corners), self.assertRaises(ScanError):
                validate_corners(corners, (100, 100))

    def test_exif_orientation_and_transparent_background(self):
        photo = Image.new('RGB', (80, 120), 'white')
        exif = Image.Exif()
        exif[274] = 6
        source = self.root / 'oriented.jpg'
        photo.save(source, exif=exif)
        loaded = load_scan_image(source)
        self.assertEqual(loaded.size, (120, 80))
        self.assertFalse(loaded.getexif())
        source = self.root / 'transparent.png'
        Image.new('RGBA', (100, 100), (0, 0, 0, 0)).save(source)
        loaded = load_scan_image(source)
        self.assertEqual(loaded.getpixel((30, 30)), (255, 255, 255))

    def _write_two_frame_jpeg(self, name, auxiliary_xmp=None, primary_xmp=None):
        """Create an MPO JPEG with distinct main/auxiliary pixels and EXIF."""
        source = self.root / name
        with Image.new('RGB', (80, 120), 'white') as photo:
            ImageDraw.Draw(photo).rectangle((0, 0, 29, 39), fill=(240, 10, 10))
            exif = Image.Exif()
            exif[274] = 6
            photo.encoderinfo = {'exif': exif}
            if primary_xmp is not None:
                photo.encoderinfo['xmp'] = primary_xmp
            with Image.new('L', (40, 60), 0) as auxiliary:
                if auxiliary_xmp is not None:
                    auxiliary.encoderinfo = {'xmp': auxiliary_xmp}
                photo.save(source, format='MPO', save_all=True,
                           append_images=[auxiliary], quality=95)
        return source

    @staticmethod
    def _gain_map_xmp(namespace='http://ns.apple.com/pixeldatainfo/1.0/'):
        return (
            '<x:xmpmeta xmlns:x="adobe:ns:meta/">'
            '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
            f'<rdf:Description xmlns:aux="{namespace}">'
            '<aux:AuxiliaryImageType>'
            'urn:com:apple:photo:2020:aux:hdrgainmap'
            '</aux:AuxiliaryImageType>'
            '</rdf:Description></rdf:RDF></x:xmpmeta>'
        ).encode('utf-8')

    def test_apple_hdr_jpeg_uses_main_photo_and_exif_orientation(self):
        source = self._write_two_frame_jpeg('hdr-photo.JPG', self._gain_map_xmp())
        original_bytes = source.read_bytes()
        with Image.open(source) as stored:
            self.assertEqual(stored.format, 'MPO')
            self.assertEqual(stored.n_frames, 2)
        with load_scan_image(source) as loaded:
            self.assertEqual(loaded.size, (120, 80))
            self.assertEqual(loaded.mode, 'RGB')
            red = loaded.getpixel((100, 15))
            self.assertGreater(red[0], 180)
            self.assertLess(max(red[1:]), 60)
            self.assertGreater(min(loaded.getpixel((15, 15))), 220)
            self.assertFalse(loaded.getexif())
            self.assertNotIn('xmp', loaded.info)
        self.assertEqual(source.read_bytes(), original_bytes)

    def test_unidentified_mpo_frames_are_not_silently_discarded(self):
        cases = [
            ('two-photos.JPG', None, None),
            ('wrong-namespace.JPG', self._gain_map_xmp('urn:unrelated:metadata'), None),
            # A marker on the main image does not identify the second frame.
            ('main-marker-only.JPG', None, self._gain_map_xmp()),
        ]
        for name, auxiliary_xmp, primary_xmp in cases:
            with self.subTest(name=name):
                source = self._write_two_frame_jpeg(name, auxiliary_xmp, primary_xmp)
                with self.assertRaises(ScanError):
                    load_scan_image(source)

    def test_scan_size_limit_accepts_120_megapixels_without_allocating_image(self):
        for width, height in ((12000, 10000), (32000, 3750), (5712, 4284)):
            with self.subTest(size=(width, height)):
                self.assertEqual(default_corners(width, height),
                                 [(0.0, 0.0), (width - 1.0, 0.0),
                                  (width - 1.0, height - 1.0), (0.0, height - 1.0)])

    def test_scan_size_limit_rejects_excess_pixels_or_side_length(self):
        for width, height in ((12001, 10000), (10000, 12001), (32001, 2), (2, 32001)):
            with self.subTest(size=(width, height)), self.assertRaises(ScanError):
                default_corners(width, height)

    def test_export_formats_and_original_protection(self):
        source = self.root / 'photo.png'
        image = Image.new('RGB', (200, 300), 'white')
        ImageDraw.Draw(image).text((15, 25), 'SYNTHETIC SCAN', fill='black')
        image.save(source)
        original_bytes = source.read_bytes()
        for suffix in ('.png', '.jpg', '.pdf'):
            destination = self.root / ('scan' + suffix)
            export_scan(image, destination, source_path=source)
            if suffix == '.pdf':
                with pymupdf.open(destination) as document:
                    self.assertEqual(len(document), 1)
                    self.assertEqual(document[0].get_text(), '')
                    self.assertEqual(len(document[0].get_images()), 1)
                    self.assertEqual(document.embfile_count(), 0)
            else:
                with Image.open(destination) as exported:
                    self.assertEqual(exported.size, image.size)
                    self.assertFalse(exported.getexif())
            saved_bytes = destination.read_bytes()
            with self.assertRaises(ScanError):
                export_scan(image, destination, source_path=source)
            self.assertEqual(destination.read_bytes(), saved_bytes)
        with self.assertRaises(ScanError):
            export_scan(image, source, source_path=source)
        self.assertEqual(source.read_bytes(), original_bytes)

    def test_gray_and_black_white_modes(self):
        image = Image.new('RGB', (120, 160), (180, 190, 200))
        ImageDraw.Draw(image).rectangle((30, 30, 85, 100), fill=(25, 25, 25))
        gray = np.asarray(scan_image(image, default_corners(*image.size), mode='gray'))
        np.testing.assert_array_equal(gray[:, :, 0], gray[:, :, 1])
        binary = np.asarray(scan_image(image, default_corners(*image.size), mode='bw'))
        self.assertTrue(set(np.unique(binary)).issubset({0, 255}))
        self.assertEqual(int(binary[50, 50, 0]), 0)


if __name__ == '__main__':
    unittest.main()
