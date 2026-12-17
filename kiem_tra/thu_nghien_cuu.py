#!/usr/bin/env python3
"""
Unit test offline (0 gọi mạng) cho nghien_cuu.py và cau_hoi_nghien_cuu.json.

Kiểm đủ 8 điều:
1. Lọc trùng PMID/DOI, kể cả trùng giữa Europe PMC và OpenAlex (giữ 1 bản ghi, `nguon` ghi cả hai).
2. Ghép tóm tắt OpenAlex từ `abstract_inverted_index`.
3. Trần 50 bài chung cho cả hai nguồn (Europe PMC lấy trước).
4. Dừng khi gặp HTTP 429 (riêng từng nguồn, ghi lỗi vào bản tin).
5. Suy `thiet_ke` đúng 5 nhóm (tong_quan / thu_nghiem / doan_he / cat_ngang / khac).
6. Chỉ tải PDF khi truy cập mở VÀ giấy phép là CC BY / CC BY-SA / CC0 / CC BY-NC.
7. Thiếu trường / null / bản ghi rác không làm vỡ chương trình.
8. Kiểm tệp cau_hoi_nghien_cuu.json có đủ cấu trúc và câu hỏi ưu tiên Việt Nam / Đông Nam Á.
"""

from __future__ import annotations

import json
import pathlib
import shutil
import sys
import tempfile
import unittest
import urllib.error

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
FIXTURE_DIR = pathlib.Path(__file__).resolve().parent / "du_lieu_gia"
sys.path.insert(0, str(REPO_ROOT))
import nghien_cuu as nc  # noqa: E402


class FakeResearchClient(nc.ResearchClient):
    def __init__(
        self,
        epmc_payload: dict | Exception | None = None,
        oa_payload: dict | Exception | None = None,
        pdf_bytes: dict[str, bytes] | None = None,
    ) -> None:
        super().__init__(epmc_delay=0.0, openalex_delay=0.0)
        self.epmc_payload = epmc_payload
        self.oa_payload = oa_payload
        self.pdf_bytes = pdf_bytes or {}
        self.epmc_calls = 0
        self.oa_calls = 0
        self.pdf_downloads: list[str] = []

    def search_epmc(self, query: str, tu_ngay: str, den_ngay: str, page_size: int = 25) -> dict:
        self.epmc_calls += 1
        if isinstance(self.epmc_payload, Exception):
            raise self.epmc_payload
        return self.epmc_payload or {"resultList": {"result": []}}

    def search_openalex(self, search_text: str, tu_ngay: str, den_ngay: str, per_page: int = 25) -> dict:
        self.oa_calls += 1
        if isinstance(self.oa_payload, Exception):
            raise self.oa_payload
        return self.oa_payload or {"results": []}

    def download_pdf(self, url: str, dest: pathlib.Path, max_bytes: int) -> int:
        self.pdf_downloads.append(url)
        data = self.pdf_bytes.get(url, b"%PDF-1.7 fake pdf content")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        return len(data)


class TestNghienCuu(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="test_nc_"))
        self.q_path = self.tmp / "cau_hoi.json"
        self.q_path.write_text(
            json.dumps([
                {
                    "ma": "q_test_1",
                    "ten": "Câu thử 1",
                    "epmc_query": "nutrition",
                    "openalex_search": "nutrition",
                }
            ], ensure_ascii=False),
            encoding="utf-8",
        )
        self.epmc_fixture = json.loads((FIXTURE_DIR / "epmc_mau.json").read_text(encoding="utf-8"))
        self.oa_fixture = json.loads((FIXTURE_DIR / "openalex_mau.json").read_text(encoding="utf-8"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_1_and_6_and_7_dedup_cross_source_license_and_missing_fields(self) -> None:
        """Lọc trùng DOI/PMID giữa 2 nguồn, chỉ tải PDF đúng giấy phép, thiếu trường không vỡ."""
        goc = self.tmp / "run1"
        client = FakeResearchClient(epmc_payload=self.epmc_fixture, oa_payload=self.oa_fixture)
        summary = nc.run_research(goc, self.q_path, today="2026-12-17", client=client)

        # EPMC có 3 bài hợp lệ (40100001, 40100002, 40100003) + 1 bài rỗng bỏ qua.
        # OpenAlex có 3 bài hợp lệ: W9000001 trùng DOI 10.1000/nutr.2026.001 với EPMC -> gộp;
        # W9000002 (004) và W9000003 (005) là mới; W9000004 rỗng bỏ qua.
        # Tổng cộng phải còn đúng 5 bài duy nhất!
        self.assertEqual(summary["so_bai_moi"], 5)
        self.assertEqual(summary["theo_nguon"]["ca_hai"], 1)

        # Bài trùng DOI phải giữ 1 bản ghi và có cả hai nguồn
        dup_art = next(a for a in summary["bai"] if a["doi"] == "10.1000/nutr.2026.001")
        self.assertEqual(sorted(dup_art["nguon"]), ["europe_pmc", "openalex"])

        # Kiểm chỉ tải PDF cho bài OA có giấy phép CC BY (40100001) và CC BY-SA (oa_004)
        # KHÔNG tải 40100002 vì giấy phép cc by-nc-nd!
        self.assertEqual(sorted(client.pdf_downloads), [
            "https://oa.example/40100001.pdf",
            "https://oa.example/oa_004.pdf",
        ])
        self.assertEqual(summary["so_pdf_tai"], 2)
        self.assertTrue((goc / "nghien_cuu" / "2026" / "pmid_40100001.json").exists())
        self.assertTrue((goc / "nghien_cuu" / "2026" / "pmid_40100001.pdf").exists())
        self.assertFalse((goc / "nghien_cuu" / "2026" / "pmid_40100002.pdf").exists())

        # Chạy lượt 2 cùng dữ liệu -> mọi bài đã có trong nghien_cuu.jsonl -> 0 bài mới
        client2 = FakeResearchClient(epmc_payload=self.epmc_fixture, oa_payload=self.oa_fixture)
        summary2 = nc.run_research(goc, self.q_path, today="2026-12-17", client=client2)
        self.assertEqual(summary2["so_bai_moi"], 0)
        self.assertEqual(client2.pdf_downloads, [])

    def test_2_openalex_abstract_reconstruction(self) -> None:
        """Ghép đúng abstract_inverted_index của OpenAlex và an toàn khi null/rỗng."""
        w2 = self.oa_fixture["results"][1]
        text = nc.reconstruct_openalex_abstract(w2["abstract_inverted_index"])
        self.assertEqual(text, "School meals reduced obesity risk in children. School meals helped growth.")
        self.assertEqual(nc.reconstruct_openalex_abstract(None), "")
        self.assertEqual(nc.reconstruct_openalex_abstract({}), "")
        self.assertEqual(nc.reconstruct_openalex_abstract({"bad": [-1, "x"]}), "")

    def test_3_shared_cap_50_epmc_first(self) -> None:
        """Trần chung 50 bài cho cả 2 nguồn, Europe PMC lấy trước."""
        epmc_35 = {
            "resultList": {
                "result": [
                    {
                        "pmid": str(50000000 + i),
                        "doi": f"10.1000/epmc.{i}",
                        "title": f"EPMC Nutrition Article {i}",
                        "pubYear": "2026",
                        "isOpenAccess": "N",
                    }
                    for i in range(35)
                ]
            }
        }
        oa_30 = {
            "results": [
                {
                    "id": f"https://openalex.org/W800{i}",
                    "doi": f"https://doi.org/10.1000/oa.{i}",
                    "display_name": f"OpenAlex Nutrition Article {i}",
                    "publication_year": 2026,
                    "open_access": {"is_oa": False},
                }
                for i in range(30)
            ]
        }
        goc = self.tmp / "run_cap50"
        client = FakeResearchClient(epmc_payload=epmc_35, oa_payload=oa_30)
        summary = nc.run_research(goc, self.q_path, max_bai=50, today="2026-12-17", client=client)
        self.assertEqual(summary["so_bai_moi"], 50)
        self.assertEqual(summary["theo_nguon"]["europe_pmc"], 35)
        self.assertEqual(summary["theo_nguon"]["openalex"], 15)

    def test_4_stop_on_http_429(self) -> None:
        """Gặp HTTP 429 thì dừng nguồn đó cho đêm nay và ghi vào bản tin."""
        self.q_path.write_text(
            json.dumps([
                {"ma": "q1", "epmc_query": "a", "openalex_search": "a"},
                {"ma": "q2", "epmc_query": "b", "openalex_search": "b"},
            ]),
            encoding="utf-8",
        )
        err_429 = urllib.error.HTTPError("https://api.openalex.org/works", 429, "Too Many Requests", {}, None)
        goc = self.tmp / "run_429"
        client = FakeResearchClient(epmc_payload=self.epmc_fixture, oa_payload=err_429)
        summary = nc.run_research(goc, self.q_path, today="2026-12-17", client=client)
        # OpenAlex gặp 429 ở q1 -> dừng ngay, KHÔNG gọi q2
        self.assertEqual(client.oa_calls, 1)
        self.assertTrue(any("OpenAlex" in e and "429" in e for e in summary["loi"]))
        # Europe PMC vẫn chạy đủ 2 câu
        self.assertEqual(client.epmc_calls, 2)

    def test_5_infer_thiet_ke(self) -> None:
        """Suy thiết kế nghiên cứu chính xác cho đủ 5 nhóm."""
        self.assertEqual(nc.infer_thiet_ke(["Systematic Review"], "Vitamin D"), "tong_quan")
        self.assertEqual(nc.infer_thiet_ke(["Journal Article"], "A randomized controlled trial of zinc"), "thu_nghiem")
        self.assertEqual(nc.infer_thiet_ke(["article"], "Prospective cohort study of school meals"), "doan_he")
        self.assertEqual(nc.infer_thiet_ke(["article"], "Cross-sectional survey of salt intake"), "cat_ngang")
        self.assertEqual(nc.infer_thiet_ke(["Editorial"], "Commentary on food labeling"), "khac")

    def test_6_pdf_license_rules(self) -> None:
        """Kiểm chặt quy tắc giấy phép PDF OA."""
        self.assertTrue(nc.is_allowed_pdf_license(True, "cc by"))
        self.assertTrue(nc.is_allowed_pdf_license(True, "CC-BY-4.0"))
        self.assertTrue(nc.is_allowed_pdf_license(True, "cc-by-sa"))
        self.assertTrue(nc.is_allowed_pdf_license(True, "cc0"))
        self.assertTrue(nc.is_allowed_pdf_license(True, "cc-by-nc-4.0"))
        self.assertFalse(nc.is_allowed_pdf_license(False, "cc-by"))
        self.assertFalse(nc.is_allowed_pdf_license(True, "cc-by-nd"))
        self.assertFalse(nc.is_allowed_pdf_license(True, "cc-by-nc-nd"))
        self.assertFalse(nc.is_allowed_pdf_license(True, "all-rights-reserved"))
        self.assertFalse(nc.is_allowed_pdf_license(True, ""))

    def test_8_real_questions_file_valid(self) -> None:
        """Kiểm cau_hoi_nghien_cuu.json thật trong repo có 10-15 câu và có câu Việt Nam / ĐNA."""
        qs = nc.load_questions(REPO_ROOT / "cau_hoi_nghien_cuu.json")
        self.assertGreaterEqual(len(qs), 10)
        self.assertLessEqual(len(qs), 15)
        has_vn = any("vietnam" in (q.get("epmc_query") or "").lower() for q in qs)
        self.assertTrue(has_vn, "Phải có câu hỏi ưu tiên Vietnam / Southeast Asia")
        for q in qs:
            self.assertTrue(q.get("epmc_query"))
            self.assertTrue(q.get("openalex_search"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
