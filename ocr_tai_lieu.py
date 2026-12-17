#!/usr/bin/env python3
"""OCR tài liệu tiếng Việt + Anh cho các PDF bot đào về.

- PDF có sẵn chữ  -> chỉ trích ra <tên>.txt.
- PDF là ảnh scan -> Tesseract (tessdata_best vie+eng) -> <tên>_ocr.pdf (có chữ) + <tên>.txt.
- Đã có <tên>.txt thì bỏ qua (chạy lại không làm lại).
- Có trần số trang mỗi lượt và trần thời gian; tệp chưa kịp làm ghi vào danh sách `chua_ocr` để lượt sau làm.

Dùng: ocr_tai_lieu.py <thu_muc> [<thu_muc> ...] --ket-qua ocr_ket_qua.json
Biến môi trường: TESSERACT (mặc định "tesseract"), TESSDATA_DIR (thư mục chứa vie/eng.traineddata).
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time

import pymupdf

TESSERACT = os.environ.get("TESSERACT", "tesseract")
TESSDATA_DIR = os.environ.get("TESSDATA_DIR", "")
NGUONG_CHU_MOI_TRANG = 200  # dưới mức này coi là bản scan (dấu chữ ký số, watermark chỉ vài chục ký tự)
SO_TRANG_MAU = 5


def la_ban_scan(doc: "pymupdf.Document") -> bool:
    n = len(doc)
    if n == 0:
        return False
    buoc = max(1, n // SO_TRANG_MAU)
    trang = list(range(0, n, buoc))[:SO_TRANG_MAU]
    tong = sum(len(doc[i].get_text().strip()) for i in trang)
    return tong / len(trang) < NGUONG_CHU_MOI_TRANG


def _ocr_mot_trang(pdf: pathlib.Path, i: int, tam: pathlib.Path) -> tuple[int, str, pathlib.Path]:
    with pymupdf.open(pdf) as d:
        anh = tam / f"p{i:05d}.png"
        d[i].get_pixmap(dpi=300).save(anh)
    ra = tam / f"p{i:05d}"
    lenh = [TESSERACT, str(anh), str(ra), "-l", "vie+eng", "--psm", "3"]
    if TESSDATA_DIR:
        lenh += ["--tessdata-dir", TESSDATA_DIR]
    lenh += ["txt", "pdf"]
    env = dict(os.environ, OMP_THREAD_LIMIT="1")
    subprocess.run(lenh, check=True, capture_output=True, env=env, timeout=300)
    anh.unlink()
    chu = pathlib.Path(str(ra) + ".txt").read_text(encoding="utf-8", errors="replace")
    return i, chu, pathlib.Path(str(ra) + ".pdf")


def ocr_tep(pdf: pathlib.Path, so_luong: int) -> int:
    """OCR một PDF scan. Trả số trang đã làm."""
    with pymupdf.open(pdf) as d:
        n = len(d)
    with tempfile.TemporaryDirectory(prefix="ocr_") as t:
        tam = pathlib.Path(t)
        kq: dict[int, tuple[str, pathlib.Path]] = {}
        with cf.ThreadPoolExecutor(max_workers=so_luong) as ex:
            for i, chu, trang_pdf in ex.map(lambda i: _ocr_mot_trang(pdf, i, tam), range(n)):
                kq[i] = (chu, trang_pdf)
        gop = pymupdf.open()
        for i in range(n):
            with pymupdf.open(kq[i][1]) as p:
                gop.insert_pdf(p)
        gop.save(pdf.with_name(pdf.stem + "_ocr.pdf"), garbage=3, deflate=True)
        gop.close()
        chu_all = "\n".join(f"===== Trang {i + 1} =====\n{kq[i][0]}" for i in range(n))
    pdf.with_suffix(".txt").write_text(chu_all, encoding="utf-8")
    return n


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("thu_muc", nargs="+")
    ap.add_argument("--ket-qua", default="ocr_ket_qua.json")
    ap.add_argument("--max-trang", type=int, default=3000, help="Trần số trang OCR mỗi lượt")
    ap.add_argument("--max-phut", type=float, default=150.0, help="Trần thời gian mỗi lượt")
    ap.add_argument("--so-luong", type=int, default=os.cpu_count() or 2, help="Số trang chạy song song")
    a = ap.parse_args(argv)

    t0 = time.monotonic()
    han = t0 + a.max_phut * 60
    con_trang = a.max_trang
    kq = {"trich_chu": [], "ocr": [], "chua_ocr": [], "loi": [], "so_trang_ocr": 0, "so_trang": {}}

    tep = []
    for g in a.thu_muc:
        p = pathlib.Path(g)
        if p.exists():
            tep += sorted(x for x in p.rglob("*.pdf") if not x.stem.endswith("_ocr"))
    for pdf in tep:
        ten = str(pdf)
        if pdf.with_suffix(".txt").exists():
            continue
        try:
            with pymupdf.open(pdf) as d:
                scan, n = la_ban_scan(d), len(d)
                kq["so_trang"][ten] = n
                if not scan:
                    pdf.with_suffix(".txt").write_text(
                        "\n".join(f"===== Trang {i + 1} =====\n{d[i].get_text()}" for i in range(n)), encoding="utf-8")
                    kq["trich_chu"].append(ten)
                    continue
            if n > con_trang or time.monotonic() >= han:
                kq["chua_ocr"].append(ten)
                continue
            t1 = time.monotonic()
            so = ocr_tep(pdf, a.so_luong)
            con_trang -= so
            kq["so_trang_ocr"] += so
            kq["ocr"].append({"tep": ten, "trang": so, "giay": round(time.monotonic() - t1, 1)})
            print(f"[OCR] {pdf.name}: {so} trang, {time.monotonic() - t1:.0f}s", flush=True)
        except Exception as e:  # tệp hỏng không làm dừng cả lượt
            kq["loi"].append({"tep": ten, "loi": str(e)[:300]})
            print(f"[LOI] {pdf.name}: {e}", file=sys.stderr, flush=True)

    kq["giay"] = round(time.monotonic() - t0, 1)
    pathlib.Path(a.ket_qua).write_text(json.dumps(kq, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"OCR: {len(kq['ocr'])} tệp ({kq['so_trang_ocr']} trang), trích chữ {len(kq['trich_chu'])}, "
          f"để lượt sau {len(kq['chua_ocr'])}, lỗi {len(kq['loi'])}, {kq['giay']}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
