"""Independent synthetic camera geometry checks for document edge detection."""
import unittest

import cv2
import numpy as np
from PIL import Image, ImageDraw

from qingscan.scanning import detect_document_corners, validate_corners


def document_photo(landscape=False, scale=1, shadow=False):
    width, height = (600, 400) if landscape else (400, 600)
    page = Image.new('RGB', (width, height), (242, 241, 234))
    draw = ImageDraw.Draw(page)
    draw.text((30, 30), 'DOCUMENT SCANNER TEST', fill=(20, 20, 20), font_size=18)
    draw.rectangle((40, 100, width-40, height-70), outline=(30, 30, 30), width=3)
    for y in range(130, height-70, 45):
        draw.line((40, y, width-40, y), fill=(35, 35, 35), width=2)
    draw.ellipse((width-100, height-60, width-50, height-10), outline=(180, 25, 30), width=4)
    if landscape:
        size = (1000, 700)
        points = [(140, 90), (890, 70), (840, 600), (70, 560)]
    else:
        size = (800, 1000)
        points = [(130, 70), (720, 150), (650, 920), (60, 850)]
    size = tuple(value * scale for value in size)
    points = [(x * scale, y * scale) for x, y in points]
    source = np.float32([(0, 0), (width-1, 0), (width-1, height-1), (0, height-1)])
    matrix = cv2.getPerspectiveTransform(source, np.float32(points))
    pixels = cv2.warpPerspective(np.array(page), matrix, size, borderValue=(58, 72, 84))
    if shadow:
        shade = np.linspace(.62, 1.0, size[0], dtype=np.float32)
        pixels = np.clip(pixels * shade[None, :, None], 0, 255).astype('uint8')
    return Image.fromarray(pixels), points


class CornerDetectionTests(unittest.TestCase):
    def assert_detects_outer_page(self, image, expected):
        original = np.asarray(image).copy()
        result = detect_document_corners(image)
        self.assertIsNotNone(result.corners, result.message)
        validate_corners(result.corners, image.size)
        differences = np.linalg.norm(np.asarray(result.corners) - expected, axis=1)
        self.assertLess(float(differences.max()), max(image.size) * .018)
        np.testing.assert_array_equal(np.asarray(image), original)

    def test_perspective_page_not_internal_table(self):
        image, corners = document_photo()
        self.assert_detects_outer_page(image, corners)

    def test_shadow_and_landscape(self):
        for landscape in (False, True):
            image, corners = document_photo(landscape=landscape, shadow=True)
            with self.subTest(landscape=landscape):
                self.assert_detects_outer_page(image, corners)

    def test_thumbnail_coordinates_map_back_to_large_photo(self):
        image, corners = document_photo(scale=3)
        self.assert_detects_outer_page(image, corners)

    def test_uniform_and_table_only_are_not_paper_edges(self):
        for color in ('white', 'black', (130, 130, 130)):
            with self.subTest(color=color):
                self.assertIsNone(detect_document_corners(Image.new('RGB', (600, 800), color)).corners)
        for thickness in (2, 4, 8):
            image = Image.new('RGB', (600, 800), 'white')
            draw = ImageDraw.Draw(image)
            draw.rectangle((60, 80, 540, 720), outline='black', width=thickness)
            for y in range(160, 720, 80):
                draw.line((60, y, 540, y), fill='black', width=3)
            with self.subTest(thickness=thickness):
                self.assertIsNone(detect_document_corners(image).corners)

    def test_random_texture_has_no_document(self):
        noise = np.random.default_rng(789).integers(60, 180, (600, 800, 3), dtype=np.uint8)
        self.assertIsNone(detect_document_corners(Image.fromarray(noise)).corners)

    def test_two_similar_papers_are_ambiguous(self):
        image = Image.new('RGB', (1000, 700), (50, 60, 70))
        draw = ImageDraw.Draw(image)
        draw.polygon([(60, 75), (440, 90), (430, 620), (55, 600)], fill=(240, 240, 235))
        draw.polygon([(560, 90), (940, 75), (945, 600), (570, 620)], fill=(240, 240, 235))
        self.assertIsNone(detect_document_corners(image).corners)


if __name__ == '__main__':
    unittest.main()
