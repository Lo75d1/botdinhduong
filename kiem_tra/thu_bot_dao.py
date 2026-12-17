#!/usr/bin/env python3
"""
Unit test giả lập (0 gọi mạng) cho trien_khai_vps/dao_tai_lieu.py.
Kiểm đủ các luật an toàn server và 4 điểm biên bản nghiệm thu 20261217-bot-dao-claude-lan1.md:
1. Lọc nguồn đủ điều kiện (mo_duoc=true, chan_bot=false, cap in A/B/C) & magic bytes.
2. Điểm 1: Trang đổi hash (--ep-quet) nhưng URL đã có trong mục lục / trang_thai_trang -> bỏ qua TRƯỚC khi tải.
3. Điểm 2: Thiếu so_nguon.json hoặc muc_luc.jsonl -> ghi bản tin cảnh báo và trả exit code 2.
4. Điểm 3: Tên miền trả HTTP 429/403/503 -> ngưng toàn bộ tên miền đó trong lượt, chỉ gọi 1 lần.
5. Nên sửa: Trần 500 MB/ngày tính gộp dung lượng đã có sẵn trong cho_day/<hôm nay>/.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import io
import json
import pathlib
import ssl
import sys
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stdout

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
import dao_tai_lieu as bot  # noqa: E402


class FakeClient(bot.PoliteClient):
    """Client giả lập hoàn toàn offline để kiểm hành vi bot."""

    def __init__(self, pages: dict[str, bytes], files: dict[str, bytes], http_errors: dict[str, int] | None = None):
        super().__init__(delay_sec=0.0)
        self.pages = pages
        self.files = files
        self.http_errors = http_errors or {}
        self.fetch_calls: list[str] = []
        self.download_calls: list[str] = []

    def allowed_by_robots(self, url: str) -> bool:
        self._check_blocked(url)
        return True

    def fetch_text(self, url: str) -> tuple[str, bytes]:
        self._check_blocked(url)
        self.fetch_calls.append(url)
        if url in self.http_errors:
            code = self.http_errors[url]
            if code in bot.STOP_DOMAIN_HTTP_CODES:
                self.mark_domain_blocked(url, code)
            raise urllib.error.HTTPError(url, code, f"HTTP {code}", {}, None)
        return url, self.pages[url]

    def stream_download(self, url: str, dest: pathlib.Path, max_bytes: int, ext: str) -> tuple[str, int, str]:
        self._check_blocked(url)
        self.download_calls.append(url)
        if url in self.http_errors:
            code = self.http_errors[url]
            if code in bot.STOP_DOMAIN_HTTP_CODES:
                self.mark_domain_blocked(url, code)
            raise urllib.error.HTTPError(url, code, f"HTTP {code}", {}, None)
        data = self.files[url]
        if not bot.verify_magic_bytes(data[:16], ext):
            raise ValueError("Magic bytes mismatch")
        if len(data) > max_bytes:
            raise ValueError("Over max_bytes")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        return url, len(data), hashlib.sha256(data).hexdigest()


class TestBotDaoTaiLieu(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="test_bot_dao_"))
        self.so_nguon = self.tmp / "so_nguon.json"
        self.muc_luc_goc = self.tmp / "muc_luc.jsonl"
        self.muc_luc_goc.write_text("", encoding="utf-8")

    def tearDown(self) -> None:
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_sources(self, items: list[dict]) -> None:
        self.so_nguon.write_text(json.dumps({"nguon": items}, ensure_ascii=False), encoding="utf-8")

    def test_filters_and_magic_bytes(self) -> None:
        self._write_sources([
            {"ma": "ok_a", "ten": "A", "mo_duoc": True, "chan_bot": False, "cap": "A", "uu_tien": 1, "url_van_ban": "https://a.example/vb"},
            {"ma": "bad_bot", "ten": "B", "mo_duoc": True, "chan_bot": True, "cap": "B", "uu_tien": 1, "url_van_ban": "https://b.example/vb"},
            {"ma": "bad_cap", "ten": "D", "mo_duoc": True, "chan_bot": False, "cap": "D", "uu_tien": 1, "url_van_ban": "https://d.example/vb"},
            {"ma": "bad_closed", "ten": "C", "mo_duoc": False, "chan_bot": False, "cap": "C", "uu_tien": 1, "url_van_ban": "https://c.example/vb"},
        ])
        el = bot.load_eligible_sources(self.so_nguon)
        self.assertEqual([x["ma"] for x in el], ["ok_a"])
        self.assertTrue(bot.verify_magic_bytes(b"%PDF-1.7 test", ".pdf"))
        self.assertFalse(bot.verify_magic_bytes(b"<html>404</html>", ".pdf"))
        self.assertTrue(bot.verify_magic_bytes(b"PK\x03\x04...", ".docx"))
        self.assertFalse(bot.verify_magic_bytes(b"<html>err</html>", ".xlsx"))
        self.assertEqual(bot.is_doc_url("https://a.example/doc.PDF"), (True, ".pdf"))
        self.assertEqual(bot.is_doc_url("https://a.example/news.html"), (False, ""))

    def test_point1_skip_known_url_when_page_changes(self) -> None:
        """Điểm 1: Trang đổi hash (CSRF/ngày giờ) nhưng URL tệp đã tải rồi -> 0 lần gọi stream_download."""
        page_url = "https://gov.example/van-ban"
        pdf_url = "https://gov.example/files/tt29.pdf"
        self._write_sources([
            {"ma": "vn_test", "ten": "Cổng thử", "nuoc": "VN", "mo_duoc": True, "chan_bot": False, "cap": "A", "uu_tien": 1, "url_van_ban": page_url}
        ])
        goc = self.tmp / "run_p1"
        c1 = FakeClient(
            pages={page_url: b'<html><body><p>Ngay 17/12</p><a href="/files/tt29.pdf">TT 29</a></body></html>'},
            files={pdf_url: b"%PDF-1.7 noi dung that 123456"},
        )
        args1 = bot.parse_args(["--so-nguon", str(self.so_nguon), "--muc-luc-goc", str(self.muc_luc_goc), "--goc", str(goc), "--delay", "0"])
        self.assertEqual(bot.run_bot(args1, client=c1), 0)
        self.assertEqual(len(c1.download_calls), 1)

        # Lượt 2: HTML đổi ngày (hash trang đổi!) nhưng vẫn cùng link tt29.pdf -> KHÔNG được tải lại
        c2 = FakeClient(
            pages={page_url: b'<html><body><p>Ngay 18/12 - CSRF=xyz</p><a href="/files/tt29.pdf">TT 29</a></body></html>'},
            files={pdf_url: b"%PDF-1.7 noi dung that 123456"},
        )
        args2 = bot.parse_args(["--so-nguon", str(self.so_nguon), "--muc-luc-goc", str(self.muc_luc_goc), "--goc", str(goc), "--delay", "0", "--ep-quet"])
        self.assertEqual(bot.run_bot(args2, client=c2), 0)
        self.assertEqual(c2.download_calls, [], "URL đã tải phải bị bỏ qua TRƯỚC khi gọi stream_download")

    def test_point2_missing_config_writes_warning_and_exits_2(self) -> None:
        """Điểm 2: Thiếu so_nguon.json -> ghi bản tin cảnh báo vào bao_cao/<ngày>.md và thoát mã 2."""
        goc = self.tmp / "run_p2"
        args = bot.parse_args(["--so-nguon", str(self.tmp / "khong_ton_tai.json"), "--goc", str(goc)])
        rc = bot.run_bot(args)
        self.assertEqual(rc, 2)
        report = goc / "bao_cao" / f"{dt.date.today().isoformat()}.md"
        self.assertTrue(report.exists(), "Phải ghi bản tin cảnh báo khi thiếu so_nguon.json")
        self.assertIn("Thiếu tệp sổ nguồn bắt buộc", report.read_text(encoding="utf-8"))

    def test_point3_stop_domain_on_429_403_503(self) -> None:
        """Điểm 3: Gặp 429/403/503 -> ngưng toàn bộ tên miền đó trong lượt, bỏ qua các tệp/nguồn tiếp theo cùng miền."""
        p1 = "https://efsa.example/page1"
        p2 = "https://efsa.example/page2"
        f1 = "https://efsa.example/doc1.pdf"
        f2 = "https://efsa.example/doc2.pdf"
        f3 = "https://efsa.example/doc3.pdf"
        self._write_sources([
            {"ma": "s1", "ten": "EFSA 1", "mo_duoc": True, "chan_bot": False, "cap": "B", "uu_tien": 1, "url_van_ban": p1},
            {"ma": "s2", "ten": "EFSA 2", "mo_duoc": True, "chan_bot": False, "cap": "B", "uu_tien": 1, "url_van_ban": p2},
        ])
        goc = self.tmp / "run_p3"
        client = FakeClient(
            pages={
                p1: b'<a href="/doc1.pdf">D1</a><a href="/doc2.pdf">D2</a><a href="/doc3.pdf">D3</a>',
                p2: b'<a href="/doc3.pdf">D3</a>',
            },
            files={f1: b"%PDF-1.7 ok", f2: b"%PDF-1.7 ok", f3: b"%PDF-1.7 ok"},
            http_errors={f1: 429},
        )
        args = bot.parse_args(["--so-nguon", str(self.so_nguon), "--muc-luc-goc", str(self.muc_luc_goc), "--goc", str(goc), "--delay", "0"])
        self.assertEqual(bot.run_bot(args, client=client), 0)
        # Chỉ gọi tải đúng f1 (gặp 429), KHÔNG gọi f2, f3 và KHÔNG gọi p2 cùng tên miền efsa.example
        self.assertEqual(client.download_calls, [f1])
        self.assertEqual(client.fetch_calls, [p1])
        self.assertEqual(client.blocked_domains.get("efsa.example"), 429)

    def test_daily_cap_counts_existing_files_today(self) -> None:
        """Nên sửa: Trần 500 MB/ngày tính gộp dung lượng đã có trong cho_day/<hôm nay>/."""
        today = dt.date.today().isoformat()
        goc = self.tmp / "run_cap"
        day_dir = goc / "cho_day" / today / "old"
        day_dir.mkdir(parents=True, exist_ok=True)
        # Giả lập vượt trần bằng cách tạm hạ MAX_DAILY_BYTES trong test
        (day_dir / "existing.pdf").write_bytes(b"%PDF-1.7" + b"0" * 1000)
        self._write_sources([
            {"ma": "vn_cap", "ten": "Cap", "mo_duoc": True, "chan_bot": False, "cap": "A", "uu_tien": 1, "url_van_ban": "https://cap.example/p"}
        ])
        old_cap = bot.MAX_DAILY_BYTES
        try:
            bot.MAX_DAILY_BYTES = 500
            client = FakeClient(pages={"https://cap.example/p": b'<a href="/a.pdf">A</a>'}, files={})
            args = bot.parse_args(["--so-nguon", str(self.so_nguon), "--muc-luc-goc", str(self.muc_luc_goc), "--goc", str(goc), "--delay", "0"])
            self.assertEqual(bot.run_bot(args, client=client), 0)
            self.assertEqual(client.fetch_calls, [], "Đã chạm trần ngày phải ngừng ngay không quét thêm")
        finally:
            bot.MAX_DAILY_BYTES = old_cap

    def test_filter_by_country(self) -> None:
        """--nuoc VN chỉ lấy nguồn VN; --bo-nuoc VN không còn nguồn VN."""
        self._write_sources([
            {"ma": "vn_1", "ten": "VN 1", "nuoc": "VN", "mo_duoc": True, "chan_bot": False, "cap": "A", "uu_tien": 1, "url_van_ban": "https://vn1.example/vb"},
            {"ma": "vn_2", "ten": "VN 2", "nuoc": "VN", "mo_duoc": True, "chan_bot": False, "cap": "B", "uu_tien": 2, "url_van_ban": "https://vn2.example/vb"},
            {"ma": "intl_1", "ten": "WHO", "nuoc": "INTL", "mo_duoc": True, "chan_bot": False, "cap": "B", "uu_tien": 1, "url_van_ban": "https://who.example/vb"},
            {"ma": "us_1", "ten": "USDA", "nuoc": "US", "mo_duoc": True, "chan_bot": False, "cap": "B", "uu_tien": 2, "url_van_ban": "https://usda.example/vb"},
        ])
        only_vn = bot.load_eligible_sources(self.so_nguon, nuoc=bot.parse_country_filter("VN"))
        self.assertEqual([x["ma"] for x in only_vn], ["vn_1", "vn_2"])

        vn_intl = bot.load_eligible_sources(self.so_nguon, nuoc=bot.parse_country_filter("vn, intl"))
        self.assertEqual([x["ma"] for x in vn_intl], ["intl_1", "vn_1", "vn_2"])

        no_vn = bot.load_eligible_sources(self.so_nguon, bo_nuoc=bot.parse_country_filter("VN"))
        self.assertEqual([x["ma"] for x in no_vn], ["intl_1", "us_1"])
        self.assertTrue(all(x["nuoc"] != "VN" for x in no_vn))

        # Kiểm qua CLI --kho --nuoc VN và --bo-nuoc VN
        goc = self.tmp / "run_country"
        pages = {
            "https://vn1.example/vb": b'<a href="/a.pdf">A</a>',
            "https://vn2.example/vb": b'<a href="/b.pdf">B</a>',
            "https://who.example/vb": b'<a href="/w.pdf">W</a>',
            "https://usda.example/vb": b'<a href="/u.pdf">U</a>',
        }
        c_vn = FakeClient(pages=pages, files={})
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = bot.run_bot(
                bot.parse_args(["--so-nguon", str(self.so_nguon), "--goc", str(goc), "--kho", "--nuoc", "VN", "--delay", "0"]),
                client=c_vn,
            )
        self.assertEqual(rc, 0)
        self.assertEqual(c_vn.fetch_calls, ["https://vn1.example/vb", "https://vn2.example/vb"])
        out_vn = buf.getvalue()
        self.assertIn("| vn_1 | VN | vào được | 1 |", out_vn)
        self.assertIn("| vn_2 | VN | vào được | 1 |", out_vn)
        self.assertNotIn("intl_1", out_vn)

        c_non_vn = FakeClient(pages=pages, files={})
        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = bot.run_bot(
                bot.parse_args(["--so-nguon", str(self.so_nguon), "--goc", str(goc), "--kho", "--bo-nuoc", "VN", "--delay", "0"]),
                client=c_non_vn,
            )
        self.assertEqual(rc2, 0)
        self.assertEqual(c_non_vn.fetch_calls, ["https://who.example/vb", "https://usda.example/vb"])
        self.assertNotIn("vn_1", buf2.getvalue())

    def test_dry_run_status_table_classifications(self) -> None:
        """Chế độ --kho in đúng nhãn trạng thái từng nguồn: vào được, HTTP xxx, hết giờ, lỗi SSL, robots cấm."""
        self._write_sources([
            {"ma": "s_ok", "ten": "OK", "nuoc": "VN", "mo_duoc": True, "chan_bot": False, "cap": "A", "uu_tien": 1, "url_van_ban": "https://ok.example/p"},
            {"ma": "s_403", "ten": "403", "nuoc": "VN", "mo_duoc": True, "chan_bot": False, "cap": "A", "uu_tien": 2, "url_van_ban": "https://forb.example/p"},
            {"ma": "s_to", "ten": "TO", "nuoc": "VN", "mo_duoc": True, "chan_bot": False, "cap": "A", "uu_tien": 3, "url_van_ban": "https://slow.example/p"},
            {"ma": "s_ssl", "ten": "SSL", "nuoc": "VN", "mo_duoc": True, "chan_bot": False, "cap": "A", "uu_tien": 4, "url_van_ban": "https://ssl.example/p"},
            {"ma": "s_rob", "ten": "ROB", "nuoc": "VN", "mo_duoc": True, "chan_bot": False, "cap": "A", "uu_tien": 5, "url_van_ban": "https://rob.example/p"},
        ])

        class ErrorFakeClient(FakeClient):
            def allowed_by_robots(self, url: str) -> bool:
                self._check_blocked(url)
                return "rob.example" not in url

            def fetch_text(self, url: str) -> tuple[str, bytes]:
                if "slow.example" in url:
                    raise TimeoutError("timed out")
                if "ssl.example" in url:
                    raise urllib.error.URLError(ssl.SSLError("CERTIFICATE_VERIFY_FAILED"))
                return super().fetch_text(url)

        client = ErrorFakeClient(
            pages={"https://ok.example/p": b'<a href="/1.pdf">1</a><a href="/2.docx">2</a>'},
            files={},
            http_errors={"https://forb.example/p": 403},
        )
        goc = self.tmp / "run_tbl"
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = bot.run_bot(
                bot.parse_args(["--so-nguon", str(self.so_nguon), "--goc", str(goc), "--kho", "--nuoc", "VN", "--delay", "0"]),
                client=client,
            )
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn("| s_ok | VN | vào được | 2 |", out)
        self.assertIn("| s_403 | VN | HTTP 403 | 0 |", out)
        self.assertIn("| s_to | VN | hết giờ | 0 |", out)
        self.assertIn("| s_ssl | VN | lỗi SSL | 0 |", out)
        self.assertIn("| s_rob | VN | robots cấm | 0 |", out)

    def test_loose_file_catalog_and_ocr_metadata_update(self) -> None:
        """Đẩy tệp rời: mục lục có duong_drive dạng tai_lieu/<ngày>/<nguồn>/ và cập nhật so_trang, co_chu sau OCR."""
        page_url = "https://gov.example/vb"
        pdf1 = "https://gov.example/a.pdf"
        pdf2 = "https://gov.example/b.pdf"
        self._write_sources([
            {"ma": "vn_mch", "ten": "MCH", "nuoc": "VN", "mo_duoc": True, "chan_bot": False, "cap": "A", "uu_tien": 1, "url_van_ban": page_url}
        ])
        goc = self.tmp / "run_loose"
        client = FakeClient(
            pages={page_url: b'<a href="/a.pdf">Tai lieu A</a><a href="/b.pdf">Tai lieu B</a>'},
            files={pdf1: b"%PDF-1.7 doc A", pdf2: b"%PDF-1.7 doc B"},
        )
        args = bot.parse_args(["--so-nguon", str(self.so_nguon), "--muc-luc-goc", str(self.muc_luc_goc), "--goc", str(goc), "--delay", "0"])
        self.assertEqual(bot.run_bot(args, client=client), 0)

        today = dt.date.today().isoformat()
        ml_path = goc / "muc_luc_server.jsonl"
        rows = [json.loads(x) for x in ml_path.read_text(encoding="utf-8").splitlines() if x.strip()]
        self.assertEqual(len(rows), 2)
        self.assertTrue(rows[0]["duong_drive"].startswith(f"tai_lieu/{today}/vn_mch/"))

        # Giả lập kết quả OCR: tệp 1 trích chữ sẵn (6 trang), tệp 2 OCR (12 trang)
        p1_abs = str(goc / rows[0]["tep"])
        p2_abs = str(goc / rows[1]["tep"])
        ocr_json = goc / "ocr_kq.json"
        ocr_json.write_text(
            json.dumps({
                "trich_chu": [p1_abs],
                "ocr": [{"tep": p2_abs, "trang": 12, "giay": 5.0}],
                "chua_ocr": [],
                "loi": [],
                "so_trang_ocr": 12,
                "so_trang": {p1_abs: 6, p2_abs: 12},
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        updated = bot.cap_nhat_muc_luc_sau_ocr(ml_path, ocr_json, goc)
        self.assertGreaterEqual(updated, 4)

        rows_after = [json.loads(x) for x in ml_path.read_text(encoding="utf-8").splitlines() if x.strip()]
        self.assertEqual(rows_after[0]["so_trang"], 6)
        self.assertIs(rows_after[0]["co_chu"], True)
        self.assertEqual(rows_after[1]["so_trang"], 12)
        self.assertEqual(rows_after[1]["co_chu"], "ocr")


if __name__ == "__main__":
    unittest.main(verbosity=2)
