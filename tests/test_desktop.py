"""Headless product checks. Set QINGSCAN_TEST_OCR=1 to include real offline OCR."""
import os
from pathlib import Path
import socket
import tempfile
import time
import unittest
from unittest.mock import patch

os.environ["QT_QPA_PLATFORM"] = "offscreen"

import pymupdf
from PIL import Image, ImageDraw
from PySide6.QtCore import QEvent, QPointF, Qt, QThread
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

from qingscan.app import TrialWindow
from qingscan.cards import CardDialog
from qingscan.markup import MarkupDialog
from qingscan.pdf_tool import PdfDialog


class DesktopTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="轻扫 测试 ")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.sources = {}
        self.addCleanup(self.check_originals)
        self.errors = []
        hook = patch("sys.excepthook", side_effect=lambda typ, exc, tb: self.errors.append(str(exc)))
        hook.start()
        self.addCleanup(hook.stop)
        for method in ("warning", "information"):
            dialog = patch.object(QMessageBox, method, side_effect=self.message)
            dialog.start()
            self.addCleanup(dialog.stop)

    def message(self, parent, title, text, *args, **kwargs):
        self.errors.append(f"{title}: {text}")
        return QMessageBox.StandardButton.Ok

    def check_originals(self):
        self.assertFalse(self.errors)
        for path, original in self.sources.items():
            self.assertTrue(path.read_bytes() == original, path.name)

    def keep(self, path):
        self.sources[path] = path.read_bytes()
        return path

    def photo(self, name, color, size=(920, 680)):
        path = self.root / name
        with Image.new("RGB", size, "#293447") as im:
            draw = ImageDraw.Draw(im)
            draw.rectangle((80, 85, im.width-81, im.height-86), fill="#f2f3f4")
            draw.rectangle((im.width//3, im.height//3, im.width*2//3, im.height*2//3), fill=color)
            im.save(path)
        return self.keep(path)

    def open_window(self, window):
        self.addCleanup(self.destroy, window)
        window.show()
        self.app.processEvents()
        return window

    def destroy(self, window):
        # Do not open a confirmation dialog after a failed assertion.
        window.hide()
        for thread in window.findChildren(QThread):
            if thread.isRunning():
                thread.requestInterruption()
                thread.wait()
        QTest.qWait(20)  # Drain deferred viewport updates before freeing the scene.
        window.deleteLater()
        self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def settle(self, window, timeout=30):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.app.processEvents()
            jobs = getattr(window, "busy", False) or getattr(window, "worker", None)
            timers = (getattr(window, k, None) for k in ("timer", "auto_timer"))
            if not jobs and not any(t and t.isActive() for t in timers):
                self.assertFalse(self.errors)
                self.assertFalse(getattr(window, "last_error", None))
                return
            time.sleep(.01)
        self.fail(f"Timed out waiting for {window.windowTitle()}")

    def test_crop_survives_page_switch_and_a4_exports(self):
        a = self.photo("正页.jpg", "red", (680, 920))
        b = self.photo("横页.png", "blue")
        win = self.open_window(TrialWindow())
        win.open_files([a, b])
        self.settle(win)
        self.assertEqual(win.current_page.corner_source, "automatic")
        auto = win.current_page.spec.corners
        win.inset_combo.setCurrentIndex(0)
        self.settle(win)
        self.assertLess(win.current_page.spec.corners[0][0], auto[0][0])
        manual = [(105, 98), (599, 85), (599, 834), (80, 834)]
        win.source_view.set_corners(manual)
        self.assertFalse(win.export_button.isEnabled())
        self.settle(win)
        win.inset_combo.setCurrentIndex(3)
        self.settle(win)
        win.next_btn.click()
        self.settle(win)
        self.assertTrue(win.batch_export_button.isEnabled())
        win.page_list.setCurrentRow(0)
        self.settle(win)
        self.assertEqual(win.current_page.corner_source, "manual")
        self.assertEqual(win.current_page.spec.corners, tuple(manual))

        for i, size in enumerate(((2480, 3508), (3508, 2480))):
            preset = ("A4 竖版", "A4 横版")[i]
            win.output_size.setCurrentIndex(win.output_size.findText(preset, Qt.MatchFlag.MatchStartsWith))
            self.assertEqual(win.output_size.currentData(), size)
            dest = self.root / f"统一尺寸-{i}.pdf"
            win.export_pdf_to(dest)
            self.settle(win)
            with pymupdf.open(dest) as doc:
                self.assertEqual(len(doc), 2)
                for page, channel in zip(doc, (0, 2)):
                    self.assertEqual(page.get_images()[0][2:4], size)
                    pix = page.get_pixmap()
                    rgb = pix.pixel(pix.width//2, pix.height//2)
                    self.assertGreater(rgb[channel] - rgb[2-channel], 100)

    def test_default_physical_width_keeps_each_crop_and_preview(self):
        from qingscan.output import EQUAL_WIDTH, LOSSLESS, COMPACT
        win = self.open_window(TrialWindow())
        self.assertEqual([win.output_size.itemText(i) for i in range(win.output_size.count())],
                         ["统一宽度", "A4 竖版", "A4 横版"])
        self.assertEqual([win.output_quality.itemText(i) for i in range(win.output_quality.count())],
                         ["高清无损", "精简压缩"])
        self.assertEqual(win.output_mode, EQUAL_WIDTH)
        self.assertEqual(win.output_quality.currentData(), LOSSLESS)
        win.auto_check.setChecked(False)
        files = [self.photo("纵向.jpg", "red", (800, 925)),
                 self.photo("横向.png", "blue", (3050, 1320))]
        win.open_files(files)
        self.settle(win)
        sizes = [(647, 831), (3009, 1301)]
        reference = []
        for i, (width, height) in enumerate(sizes):
            win.page_list.setCurrentRow(i)
            self.settle(win)
            win.source_view.set_corners([(5, 5), (width+4, 5), (width+4, height+4), (5, height+4)])
            win.preview_button.click()
            self.settle(win)
            self.assertEqual(win.preview_view.image_size, sizes[i])
            self.assertIn("210", win.preview_label.text())
            reference.append(win.result_image.tobytes())
        specs = [page.spec for page in win.pages]
        single = self.root / "本页.pdf"
        win.export_to(single)
        self.settle(win)
        image = self.root / "本页.png"
        win.export_to(image)
        self.settle(win)
        with Image.open(image) as png:
            self.assertEqual(png.size, sizes[1])
            self.assertEqual(png.tobytes(), reference[1])
        win.preview_view.zoom(1.25)
        zoom = win.preview_view.transform().m11()
        for quality in (LOSSLESS, COMPACT):
            win.output_quality.setCurrentIndex(win.output_quality.findData(quality))
            self.assertEqual(win.output_mode, EQUAL_WIDTH)
            self.assertEqual(win.preview_view.image_size, sizes[1])
            self.assertAlmostEqual(win.preview_view.transform().m11(), zoom)
            self.assertTrue(win.batch_export_button.isEnabled())
            pdf = self.root / (quality + ".pdf")
            win.export_pdf_to(pdf)
            self.settle(win)
            with pymupdf.open(pdf) as doc:
                self.assertEqual(len(doc), 2)
                for i, (w, h) in enumerate(sizes):
                    page = doc[i]
                    self.assertAlmostEqual(page.rect.width * 25.4/72, 210, places=3)
                    self.assertAlmostEqual(page.rect.height * 25.4/72, 210*h/w, places=3)
                    ref = page.get_images()[0]
                    self.assertEqual(ref[2:4], (w, h))
                    self.assertEqual(ref[8], "FlateDecode" if quality == LOSSLESS else "DCTDecode")
                    rect, = page.get_image_rects(ref[0])
                    for edge, actual in zip(page.rect, rect):
                        self.assertAlmostEqual(edge, actual, places=3)
                    if quality == LOSSLESS:
                        self.assertEqual(pymupdf.Pixmap(doc, ref[0]).samples, reference[i])
        with pymupdf.open(single) as doc:
            ref = doc[0].get_images()[0]
            self.assertEqual(ref[2:4], sizes[1])
            self.assertAlmostEqual(doc[0].rect.width * 25.4/72, 210, places=3)
            self.assertEqual(pymupdf.Pixmap(doc, ref[0]).samples, reference[1])
        win.output_size.setCurrentIndex(1)
        self.assertEqual(win.preview_view.image_size, (2480, 3508))
        self.assertEqual(win.output_quality.currentData(), COMPACT)
        win.output_size.setCurrentIndex(0)
        self.assertEqual(win.preview_view.image_size, sizes[1])
        self.assertEqual([page.spec for page in win.pages], specs)

    def test_each_page_size_supports_both_pdf_qualities(self):
        from qingscan.output import COMPACT, LOSSLESS, fit_page

        win = self.open_window(TrialWindow())
        win.auto_check.setChecked(False)
        win.open_files([self.photo("文件.png", "red", (900, 700))])
        self.settle(win)
        win.source_view.set_corners([(80, 85), (819, 85), (819, 614), (80, 614)])
        win.preview_button.click()
        self.settle(win)
        spec = win.current_page.spec
        for i, expected in enumerate(((740, 530), (2480, 3508), (3508, 2480))):
            previous_quality = win.output_quality.currentData()
            win.output_size.setCurrentIndex(i)
            self.assertEqual(win.output_quality.currentData(), previous_quality)
            for quality in (COMPACT, LOSSLESS):
                with self.subTest(size=expected, quality=quality):
                    win.output_quality.setCurrentIndex(win.output_quality.findData(quality))
                    self.assertEqual(win.output_size.currentIndex(), i)
                    self.assertEqual(win.current_page.spec, spec)
                    self.assertEqual(win.preview_view.image_size, expected)
                    self.assertIn(win.output_quality.currentText(), win.preview_label.text())
                    path = self.root / f"scan-{i}-{quality}.pdf"
                    win.export_to(path)
                    self.assertFalse(win.output_size.isEnabled())
                    self.assertFalse(win.output_quality.isEnabled())
                    self.settle(win)
                    self.assertTrue(win.output_quality.isEnabled())
                    with pymupdf.open(path) as pdf:
                        page = pdf[0]
                        image, = page.get_images()
                        self.assertEqual(image[2:4], expected)
                        self.assertEqual(image[8], "DCTDecode" if quality == COMPACT else "FlateDecode")
                        if i:
                            self.assertAlmostEqual(page.rect.width, expected[0] * 72/300, places=3)
                            self.assertAlmostEqual(page.rect.height, expected[1] * 72/300, places=3)
                        else:
                            self.assertAlmostEqual(page.rect.width * 25.4/72, 210, places=3)
                        if quality == LOSSLESS:
                            with fit_page(win.result_image, expected) as ref:
                                data = pymupdf.Pixmap(pdf, image[0]).samples
                                self.assertTrue(data == ref.tobytes(), "Layout pixels changed in the PDF")

    def test_tall_page_keeps_crop_when_switching_to_a4(self):
        win = self.open_window(TrialWindow())
        win.auto_check.setChecked(False)
        win.open_files([self.photo("长图.png", "red", (400, 3000))])
        self.settle(win)
        points = [(120, 10), (219, 10), (219, 2909), (120, 2909)]
        win.source_view.set_corners(points)
        win.preview_button.click()
        self.settle(win)
        self.assertFalse(win.export_button.isEnabled())
        self.assertFalse(win.batch_export_button.isEnabled())
        self.assertIn("A4", win.preview_label.text())
        win.output_size.setCurrentIndex(1)
        self.assertEqual(win.preview_view.image_size, (2480, 3508))
        self.assertEqual(win.current_page.spec.corners, tuple(points))
        self.assertTrue(win.export_button.isEnabled())

    def test_free_corners_and_native_output(self):
        from qingscan.session import dimensions

        win = self.open_window(TrialWindow())
        win.auto_check.setChecked(False)
        win.open_files([self.photo("原图.png", "blue")])
        self.settle(win)
        view = win.source_view
        before = view.corners()
        start = view.mapFromScene(QPointF(*before[0]))
        end = view.mapFromScene(QPointF(before[0][0] + 72, before[0][1] + 45))
        QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseMove(view.viewport(), end, delay=15)
        QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=end)
        after = view.corners()
        self.assertNotEqual(before[0], after[0])
        self.assertEqual(before[1:], after[1:])
        win.preview_button.click()
        self.settle(win)
        win.inset_combo.setCurrentIndex(0)
        self.assertEqual(view.corners(), after)
        self.assertTrue(win.export_button.isEnabled())
        dest = self.root / "自由裁边.png"
        win.export_to(dest)
        self.settle(win)
        with Image.open(dest) as photo:
            self.assertEqual(photo.size, dimensions(after))
            self.assertEqual(photo.tobytes(), win.result_image.tobytes())

    def test_mask_and_transparent_signature_in_saved_pdf(self):
        source = self.root / "原件.pdf"
        with pymupdf.open() as doc:
            page = doc.new_page(width=360, height=480)
            page.insert_text((32, 60), "SECRET 1234", fontsize=15)
            doc.embfile_add("hidden.txt", b"private attachment")
            doc.set_metadata({"author": "Original author"})
            doc.save(source)
        sign = self.root / "签名.png"
        with Image.new("RGBA", (180, 90), (250, 0, 0, 0)) as ink:
            ImageDraw.Draw(ink).line((5, 5, 175, 85), fill="#1439ef", width=12)
            ink.save(sign)
        win = self.open_window(MarkupDialog(path=self.keep(source)))
        view = win.view
        start = view.mapFromScene(QPointF(55, 85))
        end = view.mapFromScene(QPointF(500, 225))
        QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseMove(view.viewport(), end)
        QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=end)
        self.assertEqual(win.marks[0].kind, "redact")
        win.undo_btn.click()
        self.assertFalse(win.marks)
        win.redo_btn.click()
        win.tab["sign"].click()
        win.import_signature(self.keep(sign))
        win.place(QPointF(490, 750))
        self.assertEqual(win.marks[-1].kind, "sign")
        dest = self.root / "签字副本.pdf"
        win.start_export(dest)
        self.settle(win)
        with pymupdf.open(dest) as doc:
            self.assertFalse(doc[0].get_text().strip())
            self.assertNotEqual(doc.metadata["author"], "Original author")
            self.assertEqual(doc.embfile_count(), 0)
            images = doc[0].get_images()
            self.assertEqual(len(images), 1)
            pix = pymupdf.Pixmap(doc, images[0][0])
            for x in range(80, 470, 7):
                for y in range(110, 202, 7):
                    self.assertEqual(pix.pixel(x, y), (0, 0, 0))
            r, _, b = pix.pixel(490, 750)
            self.assertGreater(b-r, 100)
            self.assertEqual(pix.pixel(410, 785), (255, 255, 255))

    def test_card_faces_swap_and_print_at_true_size(self):
        front = self.photo("正面.png", "red")
        back = self.photo("反面.jpg", "blue")
        win = self.open_window(CardDialog())
        win.import_paths([front, back])
        self.settle(win)
        win.swap.click()
        self.assertTrue(win.export.isEnabled())
        dest = self.root / "证件.png"
        win.export_to(dest)
        self.settle(win)
        with Image.open(dest) as image:
            self.assertEqual(image.size, (2480, 3508))
            self.assertAlmostEqual(image.info["dpi"][0], 300, delta=.1)
            for y, channel in ((1250, 2), (2250, 0)):
                self.assertGreater(image.getpixel((1240, y))[channel], 200)
                self.assertLess(image.getpixel((1240, y))[2-channel], 60)
                self.assertEqual(image.getpixel((710, y)), (255, 255, 255))

    def test_pdf_reorder_rotate_delete_undo_and_split(self):
        files = []
        photo = self.photo("配图.png", "green")
        for name in ("A", "B"):
            path = self.root / f"{name}.pdf"
            with pymupdf.open() as doc:
                for i in (1, 2):
                    page = doc.new_page()
                    page.insert_text((60, 60), f"{name}{i}")
                    page.insert_image(pymupdf.Rect(30, 100, 260, 270), filename=str(photo))
                doc.save(path)
            files.append(self.keep(path))
        win = self.open_window(PdfDialog())
        win.add_paths(files)
        self.settle(win)
        win.right.click()
        win.next.click()
        win.remove.click()
        self.assertEqual(len(win.pages), 3)
        win.undo.click()
        target = self.root / "整合.pdf"
        win.quality.setCurrentIndex(2)  # Downsample images; text must survive.
        with patch.object(QFileDialog, "getSaveFileName", return_value=(str(target), "PDF")), \
                patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            win.export.click()
        self.settle(win)
        expected = [("A2", 0), ("A1", 90), ("B1", 0), ("B2", 0)]
        with pymupdf.open(target) as doc:
            self.assertEqual([(p.get_text().strip(), p.rotation) for p in doc], expected)
            self.assertLess(doc[0].get_images()[0][2], 920)
        win.quality.setCurrentIndex(0)
        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(self.root)):
            win.split.click()
        self.settle(win)
        parts = sorted(win.last_export.glob("*.pdf"))
        self.assertEqual(len(parts), 4)
        for path, entry in zip(parts, expected):
            with pymupdf.open(path) as doc:
                self.assertEqual(len(doc), 1)
                self.assertEqual((doc[0].get_text().strip(), doc[0].rotation), entry)

    @unittest.skipUnless(os.getenv("QINGSCAN_TEST_OCR") == "1", "Opt in to local model inference")
    def test_offline_ocr(self):
        from qingscan.recognition import RecognitionDialog

        path = self.root / "文字.png"
        with Image.new("RGB", (1100, 320), "white") as image:
            ImageDraw.Draw(image).text((70, 90), "TOTAL 921568", font_size=96, fill="black")
            image.save(path)
        blocked = AssertionError("Network access attempted during OCR")
        with patch.object(socket.socket, "connect", side_effect=blocked) as connect, \
                patch.object(socket, "getaddrinfo", side_effect=blocked) as lookup:
            win = self.open_window(RecognitionDialog())
            win.add_files([self.keep(path)])
            self.settle(win, timeout=90)
            result = win.save_to(self.root / "提取文字.txt").read_text(encoding="utf-8")
            self.assertIn("921568", result.replace(" ", ""))
            connect.assert_not_called()
            lookup.assert_not_called()
