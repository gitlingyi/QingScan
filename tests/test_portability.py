"""Test the resources and decoders included in a clean checkout."""
import hashlib
from pathlib import Path
import tempfile
import unittest

from PIL import Image
import pillow_heif

import qingscan
from qingscan.mark_render import Source, Mark, export_copy
from qingscan.photos import read_photo
from qingscan.scanning import ScanError
from PySide6.QtCore import QRectF


class PortabilityTests(unittest.TestCase):
    def test_sample_and_icons_are_package_local(self):
        home = Path(qingscan.__file__).parent
        with Image.open(home / "sample.jpg") as image:
            self.assertEqual(image.size, (1490, 2050))
            self.assertFalse(image.getexif())
        with Image.open(home / "scan.ico") as icon:
            self.assertGreaterEqual(icon.width, 64)
        self.assertTrue((home / "style.qss").read_text(encoding="utf-8").strip())

    def test_heif_reader_has_no_machine_specific_codec_dependency(self):
        with tempfile.TemporaryDirectory() as directory:
            file = Path(directory) / "纸张 正面.HEIC"
            with Image.new("RGB", (400, 260), (9, 35, 190)) as photo:
                pillow_heif.from_pillow(photo).save(file, quality=95)
            actual = file.read_bytes()
            decoded, digest = read_photo(file)
            with decoded:
                self.assertEqual(decoded.size, (400, 260))
                self.assertGreater(decoded.getpixel((150, 90))[2], 150)
            self.assertEqual(digest, hashlib.sha256(actual).hexdigest())
            with self.assertRaises(ScanError):
                read_photo(file, expected_digest="0" * 64)
            self.assertEqual(file.read_bytes(), actual)

    def test_redaction_uses_native_pixels_across_output_strips(self):
        with tempfile.TemporaryDirectory() as folder, Image.new("RGB", (3101, 780), "white") as original:
            source = Source.load(image=original)
            self.assertLess(source.frame.width(), original.width)
            mask = Mark("redact", 0, QRectF(2200, 110, 191, 280))
            target = Path(folder) / "副本.png"
            export_copy(source, [mask], target)
            with Image.open(target) as saved:
                self.assertEqual(saved.size, original.size)
                for y in (110, 127, 128, 255, 256, 389):
                    self.assertEqual(saved.getpixel((2200, y)), (0, 0, 0))
                    self.assertEqual(saved.getpixel((2199, y)), (255, 255, 255))
                self.assertEqual(saved.getpixel((2300, 390)), (255, 255, 255))
            self.assertEqual(original.getpixel((2200, 256)), (255, 255, 255))
