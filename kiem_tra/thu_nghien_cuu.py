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
import ssl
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
        oai_pages: dict[str, bytes | Exception] | None = None,
        html_pages: dict[str, str | Exception] | None = None,
        robots_map: dict[str, str] | None = None,
    ) -> None:
        super().__init__(epmc_delay=0.0, openalex_delay=0.0)
        self.epmc_payload = epmc_payload
        self.oa_payload = oa_payload
        self.pdf_bytes = pdf_bytes or {}
        self.oai_pages = oai_pages or {}
        self.html_pages = html_pages or {}
        self.robots_map = robots_map or {}
        self.epmc_calls = 0
        self.oa_calls = 0
        self.oai_calls: list[str] = []
        self.pdf_downloads: list[str] = []
        self.ojs_pdf_downloads: list[str] = []
        self.recorded_delays: list[tuple[str, float]] = []

    def fetch_robots_txt(self, origin: str) -> str:
        return self.robots_map.get(origin, "")

    def _wait_domain(self, url: str, min_delay: float = 0.0) -> float:
        # Không sleep thật trong unit test, nhưng ghi nhận đúng delay đọc từ robots.txt để kiểm chứng
        delay = max(self.get_domain_delay(url), min_delay)
        self.recorded_delays.append((url, delay))
        return delay

    def fetch_oai_xml(self, url: str) -> bytes:
        self._wait_domain(url, min_delay=2.0)
        self.oai_calls.append(url)
        for key, val in self.oai_pages.items():
            if key in url:
                if isinstance(val, Exception):
                    raise val
                return val
        raise urllib.error.URLError("No fake OAI page")

    def fetch_html(self, url: str) -> tuple[str, str]:
        self._wait_domain(url)
        val = self.html_pages.get(url)
        if isinstance(val, Exception):
            raise val
        if val is None:
            # Sinh HTML OJS tối giản theo ID nếu bài hàng loạt không khai báo riêng
            art_id = nc.extract_ojs_article_id(url) or "1"
            return url, f'<a href="{url}/{art_id}01">PDF</a>'
        return url, val

    def download_ojs_pdf(self, url: str, dest: pathlib.Path, max_bytes: int) -> int:
        self._wait_domain(url)
        self.ojs_pdf_downloads.append(url)
        data = self.pdf_bytes.get(url, b"%PDF-1.7 fake ojs pdf")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        return len(data)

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
        summary = nc.run_research(goc, self.q_path, today="2026-12-17", client=client, tap_chi_vn_path=self.tmp / "khong_co.json")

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
        summary2 = nc.run_research(goc, self.q_path, today="2026-12-17", client=client2, tap_chi_vn_path=self.tmp / "khong_co.json")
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
        summary = nc.run_research(goc, self.q_path, max_bai=50, today="2026-12-17", client=client, tap_chi_vn_path=self.tmp / "khong_co.json")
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
        summary = nc.run_research(goc, self.q_path, today="2026-12-17", client=client, tap_chi_vn_path=self.tmp / "khong_co.json")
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

    def test_9_oai_resumption_token_bilingual_pdf_and_robots_delay(self) -> None:
        """OAI-PMH: đi hết resumptionToken, giữ tiêu đề/tóm tắt Việt+Anh, tìm link PDF OJS, Crawl-delay từ robots.txt, quyen_tep=noi_bo."""
        p1_xml = (FIXTURE_DIR / "oai_trang1.xml").read_bytes()
        p2_xml = (FIXTURE_DIR / "oai_trang2.xml").read_bytes()
        bai_html = (FIXTURE_DIR / "ojs_bai_mau.html").read_text(encoding="utf-8")

        tc_path = self.tmp / "tap_chi_vn.json"
        tc_path.write_text(json.dumps([
            {
                "ma": "jfns",
                "ten": "Tạp chí Dinh dưỡng và Thực phẩm",
                "cong": "https://jfns.example/index.php/jfns/oai",
                "lay_het": True,
                "tu_ngay_dau": "2022-01-01",
            }
        ], ensure_ascii=False), encoding="utf-8")

        client = FakeResearchClient(
            oai_pages={"resumptionToken=tok_trang_2": p2_xml, "metadataPrefix=oai_dc": p1_xml},
            html_pages={"https://jfns.example/index.php/jfns/article/view/704": bai_html},
            robots_map={"https://jfns.example": "User-agent: *\nCrawl-delay: 20\nDisallow: /admin/\n"},
        )
        goc = self.tmp / "run_oai_1"
        summary = nc.run_research(
            goc,
            REPO_ROOT / "cau_hoi_nghien_cuu.json",
            today="2026-12-17",
            client=client,
            tap_chi_vn_path=tc_path,
            chi_tap_chi_vn=True,
        )
        # --chi-tap-chi-vn không gọi Europe PMC / OpenAlex
        self.assertEqual(client.epmc_calls, 0)
        self.assertEqual(client.oa_calls, 0)
        # Đi đủ 2 trang OAI (resumptionToken)
        self.assertEqual(len(client.oai_calls), 2)
        self.assertIn("tok_trang_2", client.oai_calls[1])
        # Đọc đúng Crawl-delay=20 từ robots.txt giả (không gõ cứng)
        self.assertTrue(all(d == 20.0 for _, d in client.recorded_delays))
        # lay_het=True -> giữ đủ 3 bài hợp lệ (bỏ bài 707 status=deleted)
        self.assertEqual(summary["tap_chi_vn"]["tong_da_doc"], 3)
        self.assertEqual(summary["tap_chi_vn"]["tong_da_giu"], 3)
        # Tìm đúng link PDF từ trang bài giả 704 -> /article/download/704/512
        self.assertIn("https://jfns.example/index.php/jfns/article/download/704/512", client.ojs_pdf_downloads)
        # Kiểm cấu trúc tệp & quyen_tep=noi_bo, quyen=cong_khai_tom_tat, giữ cả Việt + Anh
        j704 = json.loads((goc / "nghien_cuu_vn" / "jfns" / "2026" / "704.json").read_text(encoding="utf-8"))
        self.assertEqual(j704["quyen"], "cong_khai_tom_tat")
        self.assertEqual(j704["quyen_tep"], "noi_bo")
        self.assertIn("Nutritional status", " ".join(j704["tieu_de_khac"]))
        self.assertIn("Cross-sectional study", j704["tom_tat"])
        self.assertTrue((goc / "nghien_cuu_vn" / "jfns" / "2026" / "704.pdf").exists())

    def test_10_oai_keyword_filter_diacritics_and_default_delay(self) -> None:
        """OAI-PMH lay_het=False: lọc từ khóa có dấu & không dấu; robots không ghi Crawl-delay thì dùng 5s."""
        p1_xml = (FIXTURE_DIR / "oai_trang1.xml").read_bytes()
        p2_xml = (FIXTURE_DIR / "oai_trang2.xml").read_bytes()
        tc_path = self.tmp / "tap_chi_vmj.json"
        tc_path.write_text(json.dumps([
            {
                "ma": "tcncyh",
                "ten": "Nghiên cứu Y học",
                "cong": "https://tcncyh.example/index.php/tcncyh/oai",
                "lay_het": False,
                "tu_ngay_dau": "",
            }
        ], ensure_ascii=False), encoding="utf-8")

        client = FakeResearchClient(
            oai_pages={"resumptionToken=tok_trang_2": p2_xml, "metadataPrefix=oai_dc": p1_xml},
            robots_map={"https://tcncyh.example": "User-agent: *\nDisallow: /login\n"},
        )
        goc = self.tmp / "run_oai_kw"
        summary = nc.run_research(
            goc,
            REPO_ROOT / "cau_hoi_nghien_cuu.json",
            today="2026-12-17",
            client=client,
            tap_chi_vn_path=tc_path,
            chi_tap_chi_vn=True,
        )
        # Đọc 3 bài: giữ 704 (có dấu 'dinh dưỡng') và 706 (không dấu 'tinh trang dinh duong'), loại 705 (khớp gối)
        self.assertEqual(summary["tap_chi_vn"]["tong_da_doc"], 3)
        self.assertEqual(summary["tap_chi_vn"]["tong_da_giu"], 2)
        self.assertEqual(client.get_domain_delay("https://tcncyh.example/index.php/tcncyh/oai"), 5.0)

    def test_11_oai_pdf_cap_60_and_blocked_portal_resilience(self) -> None:
        """Trần 60 PDF/đêm (ưu tiên bài mới trước) + cổng lỗi ghi 'tap_chi_vn: bị chặn từ máy này' và bot không dừng."""
        # Sinh 65 bài từ 2022 đến 2026
        recs_xml = []
        for i in range(65):
            nam = 2022 + (i % 5)
            ngay = f"{nam}-{(i % 12) + 1:02d}-10"
            recs_xml.append(
                f"<record><header><identifier>oai:ok:{i}</identifier><datestamp>{ngay}</datestamp></header>"
                f"<metadata><oai_dc:dc xmlns:oai_dc='http://www.openarchives.org/OAI/2.0/oai_dc/' xmlns:dc='http://purl.org/dc/elements/1.1/'>"
                f"<dc:title>Dinh duong bai {i}</dc:title><dc:date>{ngay}</dc:date>"
                f"<dc:identifier>https://ok.example/index.php/jfns/article/view/{1000 + i}</dc:identifier>"
                f"</oai_dc:dc></metadata></record>"
            )
        big_xml = (
            "<?xml version='1.0' encoding='UTF-8'?>"
            "<OAI-PMH xmlns='http://www.openarchives.org/OAI/2.0/'><ListRecords>"
            + "".join(recs_xml)
            + "</ListRecords></OAI-PMH>"
        ).encode("utf-8")

        tc_path = self.tmp / "tap_chi_2.json"
        tc_path.write_text(json.dumps([
            {"ma": "bi_chan", "ten": "Cổng lỗi", "cong": "https://blocked.example/oai", "lay_het": True, "tu_ngay_dau": "2022-01-01"},
            {"ma": "jfns", "ten": "Cổng tốt", "cong": "https://ok.example/index.php/jfns/oai", "lay_het": True, "tu_ngay_dau": "2022-01-01"},
        ], ensure_ascii=False), encoding="utf-8")

        client = FakeResearchClient(
            oai_pages={
                "blocked.example": urllib.error.URLError(ssl.SSLError("SSL handshake failed")),
                "ok.example": big_xml,
            },
            robots_map={"https://ok.example": "User-agent: *\nCrawl-delay: 20\n"},
        )
        goc = self.tmp / "run_oai_cap60"
        summary = nc.run_research(
            goc,
            REPO_ROOT / "cau_hoi_nghien_cuu.json",
            today="2026-12-17",
            client=client,
            tap_chi_vn_path=tc_path,
            chi_tap_chi_vn=True,
            vn_max_pdf=60,
        )
        # Cổng 1 lỗi phải ghi rõ "tap_chi_vn: bị chặn từ máy này" nhưng cổng 2 vẫn chạy tiếp!
        self.assertTrue(any("tap_chi_vn: bị chặn từ máy này" in e for e in summary["loi"]))
        self.assertEqual(summary["tap_chi_vn"]["tong_da_giu"], 65)
        self.assertEqual(summary["tap_chi_vn"]["tong_pdf_tai"], 60)
        self.assertEqual(summary["tap_chi_vn"]["con_cho_pdf"], 5)
        # Bài tải đầu tiên phải là bài năm 2026 (ưu tiên bài mới trước)
        state = json.loads((goc / "trang_thai_nghien_cuu.json").read_text(encoding="utf-8"))
        self.assertTrue(all(str(x["ngay"]).startswith("2022") for x in state["hang_doi_pdf_vn"]))

    def test_12_vn_anchor_rejects_5_false_positives_and_keeps_nutrition(self) -> None:
        """Biên bản lần 2: cả 5 bài lọt lưới VMJ phải bị LOẠI; 2 bài dinh dưỡng thật phải được GIỮ."""
        questions, tu_neo = nc.load_questions_and_anchors(REPO_ROOT / "cau_hoi_nghien_cuu.json")
        self.assertTrue(len(tu_neo) >= 20)

        false_positives = [
            (
                "16094",
                "Đánh giá kết quả phẫu thuật thoát vị thành bụng bẩm sinh ở trẻ sơ sinh tại Bệnh viện Nhi Trung ương. "
                "Abstract: Surgical intervention outcomes for congenital abdominal wall hernia in neonates in Vietnam medical center.",
            ),
            (
                "16095",
                "Kết quả phẫu thuật hàn xương cột sống thắt lưng ở bệnh nhân loãng xương. "
                "Abstract: Clinical outcomes of lumbar spinal fusion surgery in osteoporosis patients at a medical hospital.",
            ),
            (
                "16099",
                "Ứng dụng công nghệ in 3D trong mổ đinh Gamma 3 điều trị gãy liên mấu chuyển xương đùi ở người cao tuổi bị loãng xương. "
                "Abstract: 3D printing in Gamma 3 nailing for older elderly patients with osteoporosis.",
            ),
            (
                "16100",
                "Hiệu quả phác đồ điều trị diệt vi khuẩn Helicobacter pylori ở bệnh nhân viêm loét dạ dày tại Việt Nam. "
                "Abstract: Efficacy of quadruple therapy for H. pylori disease eradication in Vietnam.",
            ),
            (
                "16101",
                "Đặc điểm hình ảnh cắt lớp vi tính ung thư thận và đối chiếu kết quả sinh thiết ở bệnh nhân cao tuổi. "
                "Abstract: CT imaging of kidney oncology tumors in elderly patients undergoing biopsy.",
            ),
        ]
        for art_id, text in false_positives:
            matched = nc.match_vn_keywords(text, questions, tu_neo=tu_neo)
            self.assertEqual(matched, [], f"Bài không phải dinh dưỡng ({art_id}) phải bị loại, nhưng lại khớp {matched}")

        true_positives = [
            (
                "jfns_2022_2",
                "Chronic energy deficiency and associated factors among women of reproductive age in rural Vietnam. "
                "Abstract: A cross-sectional study assessing BMI and household food security.",
            ),
            (
                "jfns_2022_6",
                "Nutritional status of students aged 6 to 10 years in primary schools in Hanoi. "
                "Abstract: Prevalence of overweight, obesity and stunting among school children.",
            ),
        ]
        for art_id, text in true_positives:
            matched = nc.match_vn_keywords(text, questions, tu_neo=tu_neo)
            self.assertTrue(len(matched) > 0, f"Bài dinh dưỡng thật ({art_id}) phải được giữ")

    def test_13_international_anchor_rejects_offtopic_openalex(self) -> None:
        """Biên bản GD2 lần 1: áp từ neo (tiêu đề hoặc tóm tắt) cho OpenAlex và Europe PMC; bài ngoài ngành bị loại."""
        oa_payload = {
            "results": [
                {
                    "id": "https://openalex.org/W_REL_1",
                    "doi": "https://doi.org/10.3390/rel17121458",
                    "display_name": "The Role of Catholic Missions in Providing for Human Needs Based on the Example of the Activities of the Dehonians from Poland",
                    "publication_year": 2026,
                    "publication_date": "2026-12-12",
                    "type": "article",
                    "primary_location": {"source": {"display_name": "Religions"}},
                    "open_access": {"is_oa": True},
                    "abstract_inverted_index": {
                        "The": [0], "aim": [1], "of": [2], "this": [3], "article": [4], "was": [5],
                        "to": [6], "assess": [7], "missionary": [8], "activities": [9], "in": [10], "Poland.": [11],
                    },
                },
                {
                    "id": "https://openalex.org/W_NUTR_1",
                    "doi": "https://doi.org/10.12688/f1000research.195893.1",
                    "display_name": "Child Stunting Prevention in Southeast Asia's First 1,000 Days",
                    "publication_year": 2026,
                    "publication_date": "2026-12-14",
                    "type": "review",
                    "open_access": {"is_oa": False},
                    "abstract_inverted_index": {"Iron": [0], "supplementation": [1], "and": [2], "nutrition": [3], "care.": [4]},
                },
            ]
        }
        goc = self.tmp / "run_intl_neo"
        client = FakeResearchClient(epmc_payload={"resultList": {"result": []}}, oa_payload=oa_payload)
        summary = nc.run_research(
            goc,
            REPO_ROOT / "cau_hoi_nghien_cuu.json",
            today="2026-12-17",
            client=client,
            tap_chi_vn_path=self.tmp / "khong_co.json",
        )
        dois = [a["doi"] for a in summary["bai"]]
        self.assertNotIn("10.3390/rel17121458", dois, "Bài Religions ngoài ngành phải bị loại")
        self.assertIn("10.12688/f1000research.195893.1", dois, "Bài dinh dưỡng thật phải được giữ")


if __name__ == "__main__":
    unittest.main(verbosity=2)
