#!/usr/bin/env python3
"""Test ocr_tai_lieu.py không cần mạng: tự tạo PDF có chữ và PDF ảnh scan.
Cần Tesseract (TESSERACT, TESSDATA_DIR như khi chạy thật)."""
import json
import pathlib
import sys
import tempfile
import unittest

import pymupdf

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import ocr_tai_lieu as ocr  # noqa: E402

CHU = "Điều 1. Thông tư này hướng dẫn ghi thành phần dinh dưỡng trên nhãn thực phẩm. " * 6


def _pdf_chu(p):
    d = pymupdf.open()
    for _ in range(2):
        d.new_page().insert_textbox(pymupdf.Rect(50, 50, 550, 800), CHU, fontsize=11, fontname="helv")
    d.save(p)


def _pdf_scan(p, src):
    """Chụp trang có chữ thành ảnh rồi lưu PDF chỉ có ảnh (giống bản scan)."""
    s = pymupdf.open(src)
    d = pymupdf.open()
    for pg in s:
        pix = pg.get_pixmap(dpi=200)
        np_ = d.new_page(width=pg.rect.width, height=pg.rect.height)
        np_.insert_image(np_.rect, pixmap=pix)
    d.save(p)


class ThuOCR(unittest.TestCase):
    def test_luong(self):
        with tempfile.TemporaryDirectory() as t:
            g = pathlib.Path(t) / "cho_day" / "2026-12-17" / "nguon_a"
            g.mkdir(parents=True)
            # chữ Unicode tiếng Việt: dùng font có sẵn của PyMuPDF qua insert_htmlbox cho chắc dấu
            d = pymupdf.open()
            for _ in range(2):
                d.new_page().insert_htmlbox(pymupdf.Rect(50, 50, 550, 800), f"<p style='font-size:14px'>{CHU}</p>")
            d.save(g / "co_chu.pdf")
            _pdf_scan(g / "scan.pdf", g / "co_chu.pdf")
            (g / "da_lam.pdf").write_bytes((g / "co_chu.pdf").read_bytes())
            (g / "da_lam.txt").write_text("cũ", encoding="utf-8")
            kq_p = pathlib.Path(t) / "kq.json"

            self.assertEqual(ocr.main([str(g.parent.parent), "--ket-qua", str(kq_p)]), 0)
            kq = json.loads(kq_p.read_text(encoding="utf-8"))
            self.assertEqual([pathlib.Path(x).name for x in kq["trich_chu"]], ["co_chu.pdf"])
            self.assertEqual([pathlib.Path(x["tep"]).name for x in kq["ocr"]], ["scan.pdf"])
            self.assertTrue((g / "scan_ocr.pdf").exists())
            chu = (g / "scan.txt").read_text(encoding="utf-8")
            self.assertIn("dinh dưỡng", chu)
            self.assertIn("thực phẩm", chu)
            self.assertEqual((g / "da_lam.txt").read_text(encoding="utf-8"), "cũ")  # không làm lại
            with pymupdf.open(g / "scan_ocr.pdf") as o:
                self.assertIn("dưỡng", o[0].get_text())  # PDF ra có lớp chữ

            # lượt 2: không còn gì để làm; trần 0 trang -> scan mới để lượt sau
            _pdf_scan(g / "scan2.pdf", g / "co_chu.pdf")
            ocr.main([str(g), "--ket-qua", str(kq_p), "--max-trang", "0"])
            kq = json.loads(kq_p.read_text(encoding="utf-8"))
            self.assertEqual(kq["ocr"], [])
            self.assertEqual([pathlib.Path(x).name for x in kq["chua_ocr"]], ["scan2.pdf"])


if __name__ == "__main__":
    unittest.main()
