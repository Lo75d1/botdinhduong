#!/usr/bin/env python3
"""
Mô-đun đào nghiên cứu khoa học định kỳ từ Europe PMC và OpenAlex (100% stdlib Python 3).

Đặc điểm:
- Không cài gói ngoài (không dùng pyalex), không cần API key, không gửi email.
- Nguồn 1 (lấy trước): Europe PMC REST API (giãn >= 1.0s, gặp 429/503 dừng phần Europe PMC).
- Nguồn 2: OpenAlex API (giãn >= 0.5s <= 2 lần/giây, chỉ trang đầu không cursor, gặp 429 dừng OpenAlex).
- Lọc trùng chung 2 nguồn theo DOI trước rồi đến PMID; bài có ở cả hai nguồn giữ 1 bản ghi, `nguon` ghi cả hai.
- Trần chung 50 bài mỗi đêm cho cả 2 nguồn (Europe PMC lấy trước).
- Tải PDF toàn văn CHỈ khi truy cập mở VÀ giấy phép là CC BY / CC BY-SA / CC0 / CC BY-NC; tính vào hạn mức 500 MB/ngày.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import pathlib
import re
import ssl
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from typing import Any

EPMC_API_URL = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
OPENALEX_API_URL = "https://api.openalex.org/works"
USER_AGENT = "NutritionResearchArchiver/1.0 (non-commercial automated checker)"

EPMC_DELAY_SEC = 1.0
OPENALEX_DELAY_SEC = 0.55  # <= 2 lần/giây
OAI_DEFAULT_DELAY_SEC = 5.0
HTTP_TIMEOUT_SEC = 25
CHUNK_SIZE = 64 * 1024
MAX_FILE_BYTES = 50 * 1024 * 1024
MAX_DAILY_BYTES = 500 * 1024 * 1024
DEFAULT_MAX_ARTICLES = 50
DEFAULT_VN_MAX_META = 300
DEFAULT_VN_FIRST_BACKFILL_META = 1000
DEFAULT_VN_MAX_PDF = 60
DEFAULT_LOOKBACK_DAYS = 30
STOP_HTTP_CODES = (429, 503)

SSL_CTX = ssl.create_default_context()
try:
    SSL_CTX.set_ciphers("DEFAULT@SECLEVEL=1")
except ssl.SSLError:
    pass


def bo_dau(text: str | None) -> str:
    """Bỏ dấu tiếng Việt, chuyển chữ thường và gom khoảng trắng."""
    if not text:
        return ""
    s = str(text).replace("đ", "d").replace("Đ", "D")
    s = unicodedata.normalize("NFD", s)
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    return re.sub(r"\s+", " ", s.lower()).strip()


def parse_robots_crawl_delay(
    robots_text: str,
    user_agent: str = USER_AGENT,
    default_delay: float = OAI_DEFAULT_DELAY_SEC,
) -> float:
    """Đọc Crawl-delay từ nội dung robots.txt (không gõ cứng; không có thì dùng default_delay)."""
    if not robots_text:
        return default_delay
    try:
        rp = urllib.robotparser.RobotFileParser()
        rp.parse(robots_text.splitlines())
        cd = rp.crawl_delay(user_agent)
        if cd is None:
            cd = rp.crawl_delay("*")
        if cd is not None and float(cd) > 0:
            return float(cd)
    except Exception:
        pass
    # Fallback parse thủ công theo block User-agent
    in_star = False
    for raw_line in robots_text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        low = line.lower()
        if low.startswith("user-agent:"):
            ua = line.split(":", 1)[1].strip().lower()
            in_star = (ua == "*" or ua in user_agent.lower())
        elif in_star and low.startswith("crawl-delay:"):
            val_s = line.split(":", 1)[1].strip()
            try:
                val = float(val_s)
                if val > 0:
                    return val
            except ValueError:
                pass
    return default_delay


def extract_ojs_article_id(url: str) -> str:
    m = re.search(r"/article/view/(\d+)", str(url or ""))
    return m.group(1) if m else ""


class _HrefCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.hrefs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "a":
            href = dict(attrs).get("href")
            if href:
                self.hrefs.append(href.strip())


def extract_ojs_pdf_url(article_url: str, html_text: str) -> str:
    """Tìm link toàn văn OJS /article/view/<id>/<galley> và đổi sang /article/download/<id>/<galley>."""
    if not html_text:
        return ""
    art_id = extract_ojs_article_id(article_url)
    parser = _HrefCollector()
    try:
        parser.feed(html_text)
    except Exception:
        pass

    candidates = list(parser.hrefs)
    # Bổ sung quét regex phòng trường hợp HTML không chuẩn
    for m in re.finditer(r"https?://[^\s\"'<>]+/article/(?:view|download)/\d+/\d+", html_text):
        candidates.append(m.group(0))

    for href in candidates:
        full = urllib.parse.urljoin(article_url, href)
        m_dl = re.search(r"(/article/download/(\d+)/(\d+))", full)
        if m_dl and (not art_id or m_dl.group(2) == art_id):
            return full
        m_vw = re.search(r"(/article/view/(\d+)/(\d+))", full)
        if m_vw and (not art_id or m_vw.group(2) == art_id):
            return full.replace("/article/view/", "/article/download/", 1)
    return ""


def parse_oai_list_records(xml_bytes: bytes) -> tuple[list[dict[str, Any]], str]:
    """Phân tích XML trả về từ OAI-PMH ListRecords (oai_dc). Trả (records, resumption_token)."""
    root = ET.fromstring(xml_bytes)
    ns = {
        "oai": "http://www.openarchives.org/OAI/2.0/",
        "dc": "http://purl.org/dc/elements/1.1/",
    }
    records: list[dict[str, Any]] = []
    for rec in root.findall(".//oai:record", ns):
        hdr = rec.find("oai:header", ns)
        if hdr is not None and (hdr.attrib.get("status") or "").lower() == "deleted":
            continue
        oai_id = (hdr.findtext("oai:identifier", default="", namespaces=ns) if hdr is not None else "").strip()
        datestamp = (hdr.findtext("oai:datestamp", default="", namespaces=ns) if hdr is not None else "").strip()
        meta = rec.find("oai:metadata", ns)
        if meta is None:
            continue

        titles = [
            re.sub(r"\s+", " ", (el.text or "")).strip()
            for el in meta.findall(".//dc:title", ns)
            if (el.text or "").strip()
        ]
        if not titles:
            continue
        creators = [
            re.sub(r"\s+", " ", (el.text or "")).strip()
            for el in meta.findall(".//dc:creator", ns)
            if (el.text or "").strip()
        ][:10]
        descs = [
            re.sub(r"\s+", " ", (el.text or "")).strip()
            for el in meta.findall(".//dc:description", ns)
            if (el.text or "").strip()
        ]
        dates = [
            (el.text or "").strip()
            for el in meta.findall(".//dc:date", ns)
            if (el.text or "").strip()
        ]
        idents = [
            (el.text or "").strip()
            for el in meta.findall(".//dc:identifier", ns)
            if (el.text or "").strip()
        ]
        langs = [
            (el.text or "").strip().lower()
            for el in meta.findall(".//dc:language", ns)
            if (el.text or "").strip()
        ]
        rights = [
            re.sub(r"\s+", " ", (el.text or "")).strip()
            for el in meta.findall(".//dc:rights", ns)
            if (el.text or "").strip()
        ]

        url_goc = ""
        doi = ""
        for ident in idents:
            if not url_goc and ident.startswith(("http://", "https://")) and "/article/view/" in ident:
                url_goc = ident
            elif not doi and (ident.lower().startswith("10.") or "doi.org/10." in ident.lower()):
                doi = normalize_doi(ident)
        if not url_goc:
            for ident in idents:
                if ident.startswith(("http://", "https://")):
                    url_goc = ident
                    break

        ngay = dates[0] if dates else datestamp[:10]
        nam = _safe_year(ngay)
        tom_tat = "\n\n".join(descs)
        tieu_de_chinh = titles[0]
        tieu_de_khac = titles[1:] if len(titles) > 1 else []

        records.append({
            "oai_id": oai_id,
            "tieu_de": tieu_de_chinh,
            "tieu_de_khac": tieu_de_khac,
            "tac_gia": creators,
            "nam": nam,
            "ngay": ngay,
            "doi": doi,
            "url_goc": url_goc,
            "tom_tat": tom_tat,
            "cac_tom_tat": descs,
            "ngon_ngu": langs[0][:5] if langs else "vi",
            "giay_phep": "; ".join(rights),
            "thiet_ke": infer_thiet_ke([], " ".join(titles), tom_tat),
        })

    tok_el = root.find(".//oai:resumptionToken", ns)
    token = (tok_el.text or "").strip() if tok_el is not None and tok_el.text else ""
    return records, token


DEFAULT_VN_ANCHORS: tuple[str, ...] = (
    "dinh duong", "an uong", "che do an", "khau phan", "thuc pham", "bua an",
    "sua me", "an dam", "an bo sung", "vi chat", "vitamin", "thieu mau",
    "thap coi", "gay com", "thua can", "beo phi", "tiet che", "nuoi an",
    "suy dinh duong", "nutrition", "nutritional", "diet", "dietary", "food",
    "meal", "feeding", "breastfeeding", "micronutrient", "anemia", "anaemia",
    "stunting", "wasting", "obesity", "overweight", "malnutrition",
    "chronic energy deficiency", "sodium intake", "salt intake",
    "iron supplementation", "iron deficiency", "zinc deficiency", "folic acid",
)


# Từ tiếng Anh ngắn dễ trùng từ tiếng Việt sau khi bỏ dấu (vd: "diệt" -> "diet")
# nên phải khớp trên văn bản giữ nguyên dấu (chữ thường).
KEEP_ACCENT_KEYWORDS: set[str] = {"diet"}


def _word_match(norm_text: str, kw: str, raw_lower: str = "") -> bool:
    nkw = bo_dau(kw)
    if not nkw:
        return False
    target = raw_lower if (raw_lower and nkw in KEEP_ACCENT_KEYWORDS) else norm_text
    return bool(re.search(rf"(?<![a-z0-9\u00c0-\u1ef9]){re.escape(nkw)}(?![a-z0-9\u00c0-\u1ef9])", target))


def co_tu_neo_dinh_duong(
    text: str,
    tu_neo: list[str] | tuple[str, ...] | None = None,
) -> bool:
    """Kiểm tra có ít nhất 1 từ neo dinh dưỡng trong chuỗi (tiêu đề hoặc tóm tắt)."""
    raw_lower = (text or "").lower()
    norm = bo_dau(text)
    if not norm:
        return False
    anchors = tu_neo if tu_neo is not None else DEFAULT_VN_ANCHORS
    return any(_word_match(norm, a, raw_lower) for a in anchors)


def match_vn_keywords(
    text: str,
    questions: list[dict[str, Any]],
    tu_neo: list[str] | tuple[str, ...] | None = None,
    title_text: str | None = None,
) -> list[str]:
    """Khớp từ khóa Việt/Anh viết tay trên chữ đã bỏ dấu; BẮT BUỘC có ít nhất 1 từ neo dinh dưỡng.
    Nếu truyền `title_text`, từ neo dinh dưỡng phải xuất hiện trong tiêu đề để tránh bài đa khoa
    chỉ nhắc thoáng qua 1 từ (như 'thiếu máu' hay 'dinh dưỡng') trong tóm tắt."""
    raw_lower = (text or "").lower()
    norm = bo_dau(text)
    if not norm:
        return []

    anchor_raw = (title_text if title_text is not None else text) or ""
    anchor_raw_lower = anchor_raw.lower()
    anchor_norm = bo_dau(anchor_raw)
    anchors = tu_neo if tu_neo is not None else DEFAULT_VN_ANCHORS
    if not any(_word_match(anchor_norm, a, anchor_raw_lower) for a in anchors):
        return []

    matched: list[str] = []
    for q in questions:
        q_ma = q.get("ma")
        if not q_ma:
            continue
        kws = list(q.get("tu_khoa_vn") or []) + list(q.get("tu_khoa_en") or [])
        if any(_word_match(norm, kw, raw_lower) for kw in kws):
            matched.append(q_ma)

    # Đã có từ neo dinh dưỡng nhưng chưa khớp nhãn câu cụ thể -> vẫn giữ dưới nhãn chung
    if not matched:
        matched.append("dinh_duong_chung")
    return matched


def normalize_doi(doi: str | None) -> str:
    s = str(doi or "").strip().lower()
    for prefix in ("https://doi.org/", "http://doi.org/", "https://dx.doi.org/", "http://dx.doi.org/", "doi:"):
        if s.startswith(prefix):
            s = s[len(prefix):].strip()
    return s


def normalize_pmid(pmid: str | None) -> str:
    s = str(pmid or "").strip()
    if s.lower().startswith("https://pubmed.ncbi.nlm.nih.gov/"):
        s = s.rstrip("/").rsplit("/", 1)[-1]
    if s.lower().startswith("pmid:"):
        s = s[5:].strip()
    return s if s.isdigit() else ""


def clean_filename_stem(pmid: str, doi: str, title: str) -> str:
    if pmid:
        return f"pmid_{pmid}"
    if doi:
        cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "_", doi).strip("._-")
        if cleaned:
            return f"doi_{cleaned[:90]}"
    h = hashlib.sha256((title or "untitled").encode("utf-8")).hexdigest()[:12]
    return f"bai_{h}"


def reconstruct_openalex_abstract(inv_idx: Any) -> str:
    """Ghép abstract_inverted_index của OpenAlex thành văn bản nguyên vẹn."""
    if not isinstance(inv_idx, dict) or not inv_idx:
        return ""
    max_pos = -1
    pairs: list[tuple[int, str]] = []
    for word, positions in inv_idx.items():
        if not isinstance(word, str) or not isinstance(positions, list):
            continue
        for pos in positions:
            if isinstance(pos, int) and pos >= 0:
                pairs.append((pos, word))
                if pos > max_pos:
                    max_pos = pos
    if max_pos < 0 or max_pos > 20000:
        return ""
    tokens = [""] * (max_pos + 1)
    for pos, word in pairs:
        tokens[pos] = word
    return re.sub(r"\s+", " ", " ".join(t for t in tokens if t)).strip()


def infer_thiet_ke(loai_bai: list[str] | str | None, tieu_de: str = "", tom_tat: str = "") -> str:
    """Suy thiết kế nghiên cứu: tong_quan / thu_nghiem / doan_he / cat_ngang / khac."""
    if isinstance(loai_bai, list):
        types_str = " ".join(str(x) for x in loai_bai if x).lower()
    else:
        types_str = str(loai_bai or "").lower()
    text = f"{types_str} {(tieu_de or '').lower()} {(tom_tat or '')[:800].lower()}"

    if any(k in text for k in (
        "systematic review", "meta-analysis", "meta analysis", "umbrella review",
        "scoping review", "cochrane database syst rev",
    )):
        return "tong_quan"
    if "review" in types_str and "peer-review" not in types_str:
        return "tong_quan"
    if any(k in text for k in (
        "randomized controlled trial", "randomised controlled trial",
        "clinical trial", "double-blind", "crossover trial", "cluster randomized",
        "cluster randomised", "controlled clinical trial",
    )) or re.search(r"\brct\b", text):
        return "thu_nghiem"
    if any(k in text for k in (
        "cohort study", "prospective cohort", "retrospective cohort",
        "longitudinal study", "birth cohort", "follow-up study",
    )):
        return "doan_he"
    if any(k in text for k in (
        "cross-sectional", "cross sectional", "prevalence study",
    )):
        return "cat_ngang"
    return "khac"


def is_allowed_pdf_license(truy_cap_mo: bool, giay_phep: str | None) -> bool:
    """Chỉ cho phép tải PDF khi truy cập mở VÀ giấy phép là CC BY / CC BY-SA / CC0 / CC BY-NC."""
    if not truy_cap_mo:
        return False
    lic = re.sub(r"[\s_]+", "-", str(giay_phep or "").strip().lower())
    if not lic:
        return False
    # Chuẩn hóa URL Creative Commons nếu có
    if "creativecommons.org/publicdomain/zero" in lic:
        return True
    m = re.search(r"creativecommons\.org/licenses/([a-z-]+)/", lic)
    if m:
        lic = f"cc-{m.group(1)}"
    # Loại bỏ phiên bản kiểu -4.0, -3.0, -2.0, -1.0
    lic_base = re.sub(r"-\d+(\.\d+)?$", "", lic)
    # Tuyệt đối từ chối các giấy phép có ND (NoDerivatives)
    if "-nd" in lic_base or lic_base.endswith("nd"):
        return False
    allowed = {"cc-by", "cc-by-sa", "cc0", "cc-0", "cc-by-nc"}
    return lic_base in allowed


def _safe_year(date_str: str | None, fallback_year: Any = None) -> int:
    if isinstance(fallback_year, int) and 1900 <= fallback_year <= 2100:
        return fallback_year
    if isinstance(fallback_year, str) and fallback_year.strip().isdigit():
        y = int(fallback_year.strip())
        if 1900 <= y <= 2100:
            return y
    m = re.match(r"(\d{4})", str(date_str or "").strip())
    if m:
        return int(m.group(1))
    return dt.date.today().year


def parse_epmc_article(raw: dict[str, Any], cau_hoi_ma: str) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    tieu_de = re.sub(r"<[^>]+>", "", str(raw.get("title") or "")).strip()
    if not tieu_de:
        return None
    doi = normalize_doi(raw.get("doi"))
    pmid = normalize_pmid(raw.get("pmid"))
    pmcid = str(raw.get("pmcid") or "").strip().upper()
    if not doi and not pmid and not pmcid:
        return None

    authors: list[str] = []
    al = raw.get("authorList")
    if isinstance(al, dict) and isinstance(al.get("author"), list):
        for a in al["author"]:
            if not isinstance(a, dict):
                continue
            name = str(a.get("fullName") or a.get("collectiveName") or "").strip()
            if name:
                authors.append(name)
            if len(authors) >= 10:
                break
    elif isinstance(raw.get("authorString"), str):
        authors = [x.strip() for x in raw["authorString"].split(",") if x.strip()][:10]

    tap_chi = ""
    ji = raw.get("journalInfo")
    if isinstance(ji, dict) and isinstance(ji.get("journal"), dict):
        tap_chi = str(ji["journal"].get("title") or ji["journal"].get("medlineAbbreviation") or "").strip()
    if not tap_chi:
        tap_chi = str(raw.get("journalTitle") or "").strip()

    ngay = str(raw.get("firstPublicationDate") or raw.get("electronicPublicationDate") or "").strip()
    nam = _safe_year(ngay, raw.get("pubYear"))

    tom_tat = re.sub(r"<[^>]+>", " ", str(raw.get("abstractText") or ""))
    tom_tat = re.sub(r"\s+", " ", tom_tat).strip()

    pub_types: list[str] = []
    ptl = raw.get("pubTypeList")
    if isinstance(ptl, dict) and isinstance(ptl.get("pubType"), list):
        pub_types = [str(x).strip() for x in ptl["pubType"] if x]
    elif isinstance(raw.get("pubType"), str):
        pub_types = [raw["pubType"].strip()]

    truy_cap_mo = str(raw.get("isOpenAccess") or "").strip().upper() == "Y"
    giay_phep = str(raw.get("license") or "").strip()

    pdf_url = ""
    ftul = raw.get("fullTextUrlList")
    if isinstance(ftul, dict) and isinstance(ftul.get("fullTextUrl"), list):
        for item in ftul["fullTextUrl"]:
            if not isinstance(item, dict):
                continue
            style = str(item.get("documentStyle") or "").lower()
            avail = str(item.get("availabilityCode") or "").upper()
            u = str(item.get("url") or "").strip()
            if style == "pdf" and avail == "OA" and u.startswith(("http://", "https://")):
                pdf_url = u
                break

    if doi:
        url_goc = f"https://doi.org/{doi}"
    elif pmid:
        url_goc = f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/"
    else:
        url_goc = f"https://europepmc.org/article/PMC/{pmcid}"

    return {
        "tieu_de": tieu_de,
        "tac_gia": authors,
        "tap_chi": tap_chi,
        "nam": nam,
        "ngay": ngay,
        "doi": doi,
        "pmid": pmid,
        "pmcid": pmcid,
        "tom_tat": tom_tat,
        "loai_bai": pub_types,
        "thiet_ke": infer_thiet_ke(pub_types, tieu_de, tom_tat),
        "ngon_ngu": str(raw.get("language") or "eng").strip().lower()[:5],
        "truy_cap_mo": truy_cap_mo,
        "giay_phep": giay_phep,
        "url_goc": url_goc,
        "cau_hoi": [cau_hoi_ma],
        "nguon": ["europe_pmc"],
        "pdf_url": pdf_url,
    }


def parse_openalex_work(raw: dict[str, Any], cau_hoi_ma: str) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    tieu_de = str(raw.get("display_name") or raw.get("title") or "").strip()
    if not tieu_de:
        return None

    ids = raw.get("ids") if isinstance(raw.get("ids"), dict) else {}
    doi = normalize_doi(raw.get("doi") or ids.get("doi"))
    pmid = normalize_pmid(ids.get("pmid"))
    pmcid_raw = str(ids.get("pmcid") or "").strip()
    if pmcid_raw.lower().startswith("http"):
        pmcid_raw = pmcid_raw.rstrip("/").rsplit("/", 1)[-1]
    pmcid = pmcid_raw.upper() if pmcid_raw.upper().startswith("PMC") else ""
    if not doi and not pmid and not pmcid:
        return None

    authors: list[str] = []
    for auth in raw.get("authorships") or []:
        if not isinstance(auth, dict):
            continue
        a_obj = auth.get("author")
        if isinstance(a_obj, dict):
            name = str(a_obj.get("display_name") or "").strip()
            if name:
                authors.append(name)
        if len(authors) >= 10:
            break

    tap_chi = ""
    ploc = raw.get("primary_location") if isinstance(raw.get("primary_location"), dict) else {}
    src = ploc.get("source") if isinstance(ploc.get("source"), dict) else {}
    tap_chi = str(src.get("display_name") or "").strip()

    ngay = str(raw.get("publication_date") or "").strip()
    nam = _safe_year(ngay, raw.get("publication_year"))

    tom_tat = reconstruct_openalex_abstract(raw.get("abstract_inverted_index"))

    wtype = str(raw.get("type") or "").strip()
    pub_types = [wtype] if wtype else []

    oa = raw.get("open_access") if isinstance(raw.get("open_access"), dict) else {}
    truy_cap_mo = bool(oa.get("is_oa"))

    best_loc = raw.get("best_oa_location") if isinstance(raw.get("best_oa_location"), dict) else {}
    giay_phep = str(best_loc.get("license") or ploc.get("license") or "").strip()
    pdf_url = str(best_loc.get("pdf_url") or ploc.get("pdf_url") or oa.get("oa_url") or "").strip()
    if pdf_url and not pdf_url.startswith(("http://", "https://")):
        pdf_url = ""

    if doi:
        url_goc = f"https://doi.org/{doi}"
    elif pmid:
        url_goc = f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/"
    else:
        url_goc = str(raw.get("id") or f"https://europepmc.org/article/PMC/{pmcid}")

    return {
        "tieu_de": tieu_de,
        "tac_gia": authors,
        "tap_chi": tap_chi,
        "nam": nam,
        "ngay": ngay,
        "doi": doi,
        "pmid": pmid,
        "pmcid": pmcid,
        "tom_tat": tom_tat,
        "loai_bai": pub_types,
        "thiet_ke": infer_thiet_ke(pub_types, tieu_de, tom_tat),
        "ngon_ngu": str(raw.get("language") or "en").strip().lower()[:5],
        "truy_cap_mo": truy_cap_mo,
        "giay_phep": giay_phep,
        "url_goc": url_goc,
        "cau_hoi": [cau_hoi_ma],
        "nguon": ["openalex"],
        "pdf_url": pdf_url,
    }


def merge_article_records(base: dict[str, Any], extra: dict[str, Any]) -> None:
    """Gộp bản ghi trùng (ưu tiên giữ bản gốc, gộp `nguon`, `cau_hoi` và điền trường trống)."""
    for s in extra.get("nguon") or []:
        if s not in base["nguon"]:
            base["nguon"].append(s)
    for q in extra.get("cau_hoi") or []:
        if q not in base["cau_hoi"]:
            base["cau_hoi"].append(q)
    for key in ("doi", "pmid", "pmcid", "tom_tat", "tap_chi", "ngay", "giay_phep", "pdf_url"):
        if not base.get(key) and extra.get(key):
            base[key] = extra[key]
    if not base.get("truy_cap_mo") and extra.get("truy_cap_mo"):
        base["truy_cap_mo"] = True
    if base.get("thiet_ke") == "khac" and extra.get("thiet_ke") and extra["thiet_ke"] != "khac":
        base["thiet_ke"] = extra["thiet_ke"]


class ResearchClient:
    """HTTP client tối giản cho Europe PMC, OpenAlex và OAI-PMH tạp chí VN (stdlib-only)."""

    def __init__(self, epmc_delay: float = EPMC_DELAY_SEC, openalex_delay: float = OPENALEX_DELAY_SEC) -> None:
        self.epmc_delay = epmc_delay
        self.openalex_delay = openalex_delay
        self._last_ts: dict[str, float] = {}
        self._domain_delays: dict[str, float] = {}

    def _wait(self, bucket: str, delay: float) -> None:
        if delay <= 0:
            return
        now = time.monotonic()
        prev = self._last_ts.get(bucket)
        if prev is not None:
            wait = delay - (now - prev)
            if wait > 0:
                time.sleep(wait)
        self._last_ts[bucket] = time.monotonic()

    def fetch_robots_txt(self, origin: str) -> str:
        req = urllib.request.Request(f"{origin}/robots.txt", headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=15, context=SSL_CTX) as resp:
            return resp.read(256 * 1024).decode("utf-8", errors="replace")

    def get_domain_delay(self, url: str) -> float:
        """Đọc robots.txt mỗi lượt cho tên miền, trả Crawl-delay (mặc định 5s nếu không ghi)."""
        parsed = urllib.parse.urlparse(url)
        dom = parsed.netloc.lower()
        if dom not in self._domain_delays:
            origin = f"{parsed.scheme}://{parsed.netloc}"
            try:
                raw = self.fetch_robots_txt(origin)
                self._domain_delays[dom] = parse_robots_crawl_delay(raw, USER_AGENT, OAI_DEFAULT_DELAY_SEC)
            except Exception:
                self._domain_delays[dom] = OAI_DEFAULT_DELAY_SEC
        return self._domain_delays[dom]

    def _wait_domain(self, url: str, min_delay: float = 0.0) -> float:
        dom = urllib.parse.urlparse(url).netloc.lower()
        delay = max(self.get_domain_delay(url), min_delay)
        self._wait(f"dom:{dom}", delay)
        return delay

    def fetch_oai_xml(self, url: str) -> bytes:
        self._wait_domain(url, min_delay=2.0)
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/xml, text/xml"})
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SEC, context=SSL_CTX) as resp:
            return resp.read(8 * 1024 * 1024)

    def fetch_html(self, url: str) -> tuple[str, str]:
        self._wait_domain(url)
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SEC, context=SSL_CTX) as resp:
            final_url = resp.geturl()
            raw = resp.read(2 * 1024 * 1024)
        return final_url, raw.decode("utf-8", errors="replace")

    def download_ojs_pdf(self, url: str, dest: pathlib.Path, max_bytes: int) -> int:
        """Tải PDF từ OJS: tôn trọng Crawl-delay, chỉ nhận Content-Type application/pdf và %PDF."""
        self._wait_domain(url)
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SEC + 15, context=SSL_CTX) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if "application/pdf" not in ctype:
                raise ValueError(f"Content-Type không phải application/pdf ({ctype or 'trống'})")
            cl = resp.headers.get("Content-Length")
            if cl and cl.isdigit() and int(cl) > max_bytes:
                raise ValueError(f"PDF vượt trần dung lượng ({int(cl)} > {max_bytes})")
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_suffix(".pdf.part")
            total = 0
            checked = False
            try:
                with open(tmp, "wb") as fout:
                    while True:
                        chunk = resp.read(CHUNK_SIZE)
                        if not chunk:
                            break
                        if not checked:
                            if not chunk.startswith(b"%PDF"):
                                raise ValueError("Nội dung không phải PDF (%PDF)")
                            checked = True
                        total += len(chunk)
                        if total > max_bytes:
                            raise ValueError(f"PDF vượt trần {max_bytes // (1024 * 1024)} MB")
                        fout.write(chunk)
                if total == 0:
                    raise ValueError("PDF rỗng")
                os.replace(tmp, dest)
                return total
            except Exception:
                if tmp.exists():
                    try:
                        tmp.unlink()
                    except OSError:
                        pass
                raise

    def _get_json(self, url: str, bucket: str, delay: float) -> dict[str, Any]:
        self._wait(bucket, delay)
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SEC, context=SSL_CTX) as resp:
            data = resp.read(8 * 1024 * 1024)
        return json.loads(data.decode("utf-8", errors="replace"))

    def search_epmc(self, query: str, tu_ngay: str, den_ngay: str, page_size: int = 25) -> dict[str, Any]:
        full_q = f"({query}) AND FIRST_PDATE:[{tu_ngay} TO {den_ngay}]"
        params = urllib.parse.urlencode({
            "query": full_q,
            "format": "json",
            "resultType": "core",
            "pageSize": min(max(1, page_size), 100),
            "sort": "P_PDATE_D desc",
        })
        return self._get_json(f"{EPMC_API_URL}?{params}", "epmc", self.epmc_delay)

    def search_openalex(self, search_text: str, tu_ngay: str, den_ngay: str, per_page: int = 25) -> dict[str, Any]:
        params = urllib.parse.urlencode({
            "search": search_text,
            "filter": f"from_publication_date:{tu_ngay},to_publication_date:{den_ngay}",
            "per-page": min(max(1, per_page), 100),
            "sort": "publication_date:desc",
        })
        return self._get_json(f"{OPENALEX_API_URL}?{params}", "openalex", self.openalex_delay)

    def download_pdf(self, url: str, dest: pathlib.Path, max_bytes: int) -> int:
        self._wait("pdf", 1.0)
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SEC + 15, context=SSL_CTX) as resp:
            cl = resp.headers.get("Content-Length")
            if cl and cl.isdigit() and int(cl) > max_bytes:
                raise ValueError(f"PDF vượt trần dung lượng ({int(cl)} > {max_bytes})")
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_suffix(".pdf.part")
            total = 0
            checked = False
            try:
                with open(tmp, "wb") as fout:
                    while True:
                        chunk = resp.read(CHUNK_SIZE)
                        if not chunk:
                            break
                        if not checked:
                            if not chunk.startswith(b"%PDF"):
                                raise ValueError("Nội dung không phải PDF (%PDF)")
                            checked = True
                        total += len(chunk)
                        if total > max_bytes:
                            raise ValueError(f"PDF vượt trần {max_bytes // (1024 * 1024)} MB")
                        fout.write(chunk)
                if total == 0:
                    raise ValueError("PDF rỗng")
                os.replace(tmp, dest)
                return total
            except Exception:
                if tmp.exists():
                    try:
                        tmp.unlink()
                    except OSError:
                        pass
                raise


def load_known_research(jsonl_path: pathlib.Path) -> tuple[set[str], set[str], set[str]]:
    """Nạp tập DOI, PMID và url_goc đã có từ nghien_cuu.jsonl."""
    dois: set[str] = set()
    pmids: set[str] = set()
    urls: set[str] = set()
    if not jsonl_path.exists():
        return dois, pmids, urls
    for line in jsonl_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        d = normalize_doi(obj.get("doi"))
        p = normalize_pmid(obj.get("pmid"))
        u = str(obj.get("url_goc") or "").strip()
        if d:
            dois.add(d)
        if p:
            pmids.add(p)
        if u:
            urls.add(u)
    return dois, pmids, urls


def load_vn_journals(path: pathlib.Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError("tap_chi_vn.json phải là mảng JSON")
    return [j for j in raw if isinstance(j, dict) and j.get("ma") and j.get("cong")]


def load_questions_and_anchors(path: pathlib.Path) -> tuple[list[dict[str, Any]], list[str]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        qs = [q for q in (raw.get("cau_hoi") or []) if isinstance(q, dict) and q.get("ma")]
        anchors = [str(x).strip() for x in (raw.get("tu_neo") or []) if str(x).strip()]
        return qs, (anchors or list(DEFAULT_VN_ANCHORS))
    if isinstance(raw, list):
        return [q for q in raw if isinstance(q, dict) and q.get("ma")], list(DEFAULT_VN_ANCHORS)
    raise ValueError("cau_hoi_nghien_cuu.json phải là đối tượng {tu_neo, cau_hoi} hoặc mảng JSON")


def load_questions(path: pathlib.Path) -> list[dict[str, Any]]:
    qs, _ = load_questions_and_anchors(path)
    return qs


def format_research_report_section(summary: dict[str, Any]) -> list[str]:
    """Định dạng phần `## Nghiên cứu` để ghép vào bản tin đêm."""
    lines = [
        "## Nghiên cứu",
        f"- **Khoảng ngày lọc:** `{summary['tu_ngay']}` → `{summary['den_ngay']}`",
    ]
    if not summary.get("chi_tap_chi_vn"):
        lines.extend([
            f"- **Quốc tế (Europe PMC + OpenAlex):** {summary['so_bai_moi']} bài mới (trần {summary['tran_bai']}/đêm) | **PDF OA:** {summary['so_pdf_tai']} ({summary['bytes_pdf'] / (1024 * 1024):.2f} MB)",
            f"- **Theo nguồn quốc tế:** Europe PMC: {summary['theo_nguon'].get('europe_pmc', 0)} | OpenAlex: {summary['theo_nguon'].get('openalex', 0)} | Có ở cả 2 nguồn: {summary['theo_nguon'].get('ca_hai', 0)}",
        ])
        if summary.get("theo_cau_hoi"):
            parts = [f"`{k}`: {v}" for k, v in sorted(summary["theo_cau_hoi"].items())]
            lines.append("- **Theo câu hỏi:** " + ", ".join(parts))

    vn = summary.get("tap_chi_vn")
    if vn is not None:
        lines.append(
            f"- **Tạp chí VN (OAI-PMH):** đọc {vn['tong_da_doc']} | giữ mới {vn['tong_da_giu']} | "
            f"PDF nội bộ tải {vn['tong_pdf_tai']}/{vn['tran_pdf']} ({vn['bytes_pdf'] / (1024 * 1024):.2f} MB) | "
            f"còn chờ tải PDF: {vn['con_cho_pdf']}"
        )
        for ma, st in sorted((vn.get("theo_tap_chi") or {}).items()):
            lines.append(
                f"  - `{ma}` (Crawl-delay {st['delay']:.0f}s): đọc {st['da_doc']}, giữ {st['da_giu']}, PDF {st['pdf_tai']}"
                + (f" — {st['trang_thai']}" if st.get("trang_thai") else "")
            )

    if summary.get("loi"):
        lines.append("- **Lỗi / dừng sớm:**")
        for err in summary["loi"]:
            lines.append(f"  - {err}")
    else:
        lines.append("- **Lỗi:** *(Không có)*")
    return lines


def run_vn_journals(
    goc: pathlib.Path,
    tap_chi_path: pathlib.Path,
    questions: list[dict[str, Any]],
    tu_neo: list[str],
    known_dois: set[str],
    known_pmids: set[str],
    known_urls: set[str],
    prev_state: dict[str, Any],
    *,
    today_str: str,
    remaining_daily_bytes: int,
    max_meta_normal: int = DEFAULT_VN_MAX_META,
    max_meta_first_backfill: int = DEFAULT_VN_FIRST_BACKFILL_META,
    max_pdf: int = DEFAULT_VN_MAX_PDF,
    kho: bool = False,
    client: ResearchClient,
    errors: list[str],
) -> dict[str, Any]:
    """Đào nguồn thứ 3: tạp chí VN qua OAI-PMH (tôn trọng Crawl-delay từ robots.txt, tải PDF nội bộ)."""
    journals = load_vn_journals(tap_chi_path)
    vn_state = prev_state.setdefault("tap_chi_vn", {})
    pdf_queue: list[dict[str, Any]] = list(prev_state.get("hang_doi_pdf_vn") or [])
    queued_keys = {str(x.get("url_goc") or "") for x in pdf_queue if isinstance(x, dict)}

    jsonl_path = goc / "nghien_cuu.jsonl"
    out_root = goc / "nghien_cuu_vn"
    today_date = dt.date.fromisoformat(today_str)

    theo_tap_chi: dict[str, dict[str, Any]] = {}
    tong_da_doc = 0
    tong_da_giu = 0
    new_vn_records: list[dict[str, Any]] = []

    for j in journals:
        ma = j["ma"]
        ten = j.get("ten") or ma
        cong = str(j["cong"]).strip()
        lay_het = bool(j.get("lay_het"))
        tu_ngay_dau = str(j.get("tu_ngay_dau") or "").strip()

        j_state = vn_state.get(ma) if isinstance(vn_state.get(ma), dict) else {}
        lan_dau = not bool(j_state.get("lan_chay_cuoi"))
        if not lan_dau:
            from_date = str(j_state["lan_chay_cuoi"])
        elif lay_het and tu_ngay_dau:
            from_date = tu_ngay_dau
        else:
            from_date = (today_date - dt.timedelta(days=DEFAULT_LOOKBACK_DAYS)).isoformat()

        meta_cap = max_meta_first_backfill if (lay_het and lan_dau) else max_meta_normal
        da_doc = 0
        da_giu = 0
        delay_used = client.get_domain_delay(cong)
        theo_tap_chi[ma] = {"da_doc": 0, "da_giu": 0, "pdf_tai": 0, "delay": delay_used, "trang_thai": ""}

        # Đi hết resumptionToken cho tới khi hết hoặc chạm meta_cap
        token = ""
        first_page = True
        blocked = False
        while da_giu < meta_cap:
            if first_page:
                q_url = f"{cong}?{urllib.parse.urlencode({'verb': 'ListRecords', 'metadataPrefix': 'oai_dc', 'from': from_date})}"
                first_page = False
            elif token:
                q_url = f"{cong}?{urllib.parse.urlencode({'verb': 'ListRecords', 'resumptionToken': token})}"
            else:
                break

            try:
                xml_bytes = client.fetch_oai_xml(q_url)
            except Exception as exc:
                errors.append(f"tap_chi_vn: bị chặn từ máy này (`{ma}` — {exc})")
                theo_tap_chi[ma]["trang_thai"] = "bị chặn từ máy này"
                blocked = True
                break

            try:
                recs, next_token = parse_oai_list_records(xml_bytes)
            except ET.ParseError as pe:
                errors.append(f"tap_chi_vn: lỗi XML tại `{ma}` ({pe})")
                theo_tap_chi[ma]["trang_thai"] = "lỗi XML"
                break

            for rec in recs:
                da_doc += 1
                doi = rec["doi"]
                url_goc = rec["url_goc"]
                if (doi and doi in known_dois) or (url_goc and url_goc in known_urls):
                    continue

                title_joined = f"{rec['tieu_de']} {' '.join(rec['tieu_de_khac'])}".strip()
                full_joined = f"{title_joined} {rec['tom_tat']}".strip()
                if lay_het:
                    cau_hoi = match_vn_keywords(
                        full_joined,
                        questions,
                        tu_neo=tu_neo,
                        title_text=title_joined,
                    )
                    if not cau_hoi:
                        cau_hoi = ["tap_chi_vn_lay_het"]
                else:
                    cau_hoi = match_vn_keywords(
                        full_joined,
                        questions,
                        tu_neo=tu_neo,
                        title_text=title_joined,
                    )
                    if not cau_hoi:
                        continue

                art_id = extract_ojs_article_id(url_goc)
                stem = art_id if art_id else clean_filename_stem("", doi, rec["tieu_de"])
                nam = rec["nam"]
                json_rel = f"nghien_cuu_vn/{ma}/{nam}/{stem}.json"

                record_out = {
                    "tieu_de": rec["tieu_de"],
                    "tieu_de_khac": rec["tieu_de_khac"],
                    "tac_gia": rec["tac_gia"],
                    "tap_chi": ten,
                    "ma_tap_chi": ma,
                    "nam": nam,
                    "ngay": rec["ngay"],
                    "doi": doi,
                    "pmid": "",
                    "pmcid": "",
                    "tom_tat": rec["tom_tat"],
                    "loai_bai": ["journal_article_vn"],
                    "thiet_ke": rec["thiet_ke"],
                    "ngon_ngu": rec["ngon_ngu"],
                    "truy_cap_mo": True,
                    "giay_phep": rec["giay_phep"],
                    "quyen": "cong_khai_tom_tat",
                    "quyen_tep": "noi_bo",
                    "url_goc": url_goc,
                    "cau_hoi": cau_hoi,
                    "nguon": [f"tap_chi_vn:{ma}"],
                }

                if not kho:
                    dest_json = out_root / ma / str(nam) / f"{stem}.json"
                    dest_json.parent.mkdir(parents=True, exist_ok=True)
                    dest_json.write_text(json.dumps(record_out, ensure_ascii=False, indent=2), encoding="utf-8")
                    with open(jsonl_path, "a", encoding="utf-8") as jf:
                        idx_row = {
                            "id": f"{ma}_{stem}",
                            "doi": doi,
                            "pmid": "",
                            "pmcid": "",
                            "url_goc": url_goc,
                            "tieu_de": rec["tieu_de"],
                            "nam": nam,
                            "ngay": rec["ngay"],
                            "thiet_ke": rec["thiet_ke"],
                            "quyen": "cong_khai_tom_tat",
                            "quyen_tep": "noi_bo",
                            "nguon": [f"tap_chi_vn:{ma}"],
                            "cau_hoi": cau_hoi,
                            "duong_drive": json_rel,
                            "duong_drive_pdf": "",
                            "ngay_ghi": today_str,
                        }
                        jf.write(json.dumps(idx_row, ensure_ascii=False) + "\n")

                if doi:
                    known_dois.add(doi)
                if url_goc:
                    known_urls.add(url_goc)
                    if url_goc not in queued_keys:
                        pdf_queue.append({
                            "ma_tap_chi": ma,
                            "nam": nam,
                            "stem": stem,
                            "ngay": rec["ngay"] or f"{nam}-01-01",
                            "url_goc": url_goc,
                        })
                        queued_keys.add(url_goc)

                new_vn_records.append(record_out)
                da_giu += 1
                if da_giu >= meta_cap:
                    break

            token = next_token
            if not token:
                break

        theo_tap_chi[ma]["da_doc"] = da_doc
        theo_tap_chi[ma]["da_giu"] = da_giu
        tong_da_doc += da_doc
        tong_da_giu += da_giu
        if not blocked and not kho:
            vn_state[ma] = {"lan_chay_cuoi": today_str}

    # === Tải PDF nội bộ từ hàng đợi (ưu tiên bài mới trước, trần 60 PDF/đêm & 500 MB/ngày) ===
    pdf_queue.sort(key=lambda x: str(x.get("ngay") or ""), reverse=True)
    tong_pdf_tai = 0
    bytes_pdf = 0
    rem_bytes = max(0, remaining_daily_bytes)
    still_pending: list[dict[str, Any]] = []

    if not kho:
        for item in pdf_queue:
            if tong_pdf_tai >= max_pdf or rem_bytes <= 0:
                still_pending.append(item)
                continue
            ma = item["ma_tap_chi"]
            nam = item["nam"]
            stem = item["stem"]
            url_goc = item["url_goc"]
            pdf_dest = out_root / ma / str(nam) / f"{stem}.pdf"
            if pdf_dest.exists():
                continue
            try:
                final_art_url, html_text = client.fetch_html(url_goc)
                pdf_url = extract_ojs_pdf_url(final_art_url, html_text)
                if not pdf_url:
                    errors.append(f"tap_chi_vn: không tìm thấy link PDF cho `{ma}/{stem}` ({url_goc})")
                    continue
                sz = client.download_ojs_pdf(pdf_url, pdf_dest, min(MAX_FILE_BYTES, rem_bytes))
                tong_pdf_tai += 1
                bytes_pdf += sz
                rem_bytes -= sz
                if ma in theo_tap_chi:
                    theo_tap_chi[ma]["pdf_tai"] += 1
                # Cập nhật tệp JSON bài viết kèm đường dẫn PDF và quyen_tep = noi_bo
                json_dest = out_root / ma / str(nam) / f"{stem}.json"
                if json_dest.exists():
                    try:
                        obj = json.loads(json_dest.read_text(encoding="utf-8"))
                        obj["tep_pdf"] = f"nghien_cuu_vn/{ma}/{nam}/{stem}.pdf"
                        obj["quyen_tep"] = "noi_bo"
                        json_dest.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
                    except Exception:
                        pass
            except Exception as exc:
                errors.append(f"tap_chi_vn: bị chặn từ máy này khi tải PDF `{ma}/{stem}` ({exc})")
                # Giữ lại để thử lại đêm sau nếu lỗi mạng/chặn tạm thời
                still_pending.append(item)
    else:
        still_pending = pdf_queue

    prev_state["hang_doi_pdf_vn"] = still_pending

    return {
        "tong_da_doc": tong_da_doc,
        "tong_da_giu": tong_da_giu,
        "tong_pdf_tai": tong_pdf_tai,
        "tran_pdf": max_pdf,
        "bytes_pdf": bytes_pdf,
        "con_cho_pdf": len(still_pending),
        "theo_tap_chi": theo_tap_chi,
        "bai": new_vn_records,
    }


def run_research(
    goc: pathlib.Path,
    cau_hoi_path: pathlib.Path,
    *,
    max_bai: int = DEFAULT_MAX_ARTICLES,
    remaining_daily_bytes: int = MAX_DAILY_BYTES,
    kho: bool = False,
    today: str | None = None,
    tu_ngay_override: str = "",
    client: ResearchClient | None = None,
    page_size: int = 25,
    tap_chi_vn_path: pathlib.Path | None = None,
    chi_tap_chi_vn: bool = False,
    vn_max_meta: int = DEFAULT_VN_MAX_META,
    vn_first_backfill_meta: int = DEFAULT_VN_FIRST_BACKFILL_META,
    vn_max_pdf: int = DEFAULT_VN_MAX_PDF,
) -> dict[str, Any]:
    """Chạy 1 lượt đào nghiên cứu (Europe PMC + OpenAlex + tạp chí VN OAI-PMH)."""
    today_str = today or dt.date.today().isoformat()
    today_date = dt.date.fromisoformat(today_str)

    state_path = goc / "trang_thai_nghien_cuu.json"
    jsonl_path = goc / "nghien_cuu.jsonl"
    out_root = goc / "nghien_cuu"

    prev_state: dict[str, Any] = {}
    if state_path.exists():
        try:
            prev_state = json.loads(state_path.read_text(encoding="utf-8"))
        except Exception:
            prev_state = {}

    if tu_ngay_override:
        tu_ngay = tu_ngay_override
    elif prev_state.get("lan_chay_cuoi"):
        tu_ngay = str(prev_state["lan_chay_cuoi"])
    else:
        tu_ngay = (today_date - dt.timedelta(days=DEFAULT_LOOKBACK_DAYS)).isoformat()

    questions, tu_neo = load_questions_and_anchors(cau_hoi_path)
    known_dois, known_pmids, known_urls = load_known_research(jsonl_path)
    if client is None:
        client = ResearchClient()

    session_articles: list[dict[str, Any]] = []
    session_by_doi: dict[str, dict[str, Any]] = {}
    session_by_pmid: dict[str, dict[str, Any]] = {}
    errors: list[str] = []

    def _find_session_dup(art: dict[str, Any]) -> dict[str, Any] | None:
        if art["doi"] and art["doi"] in session_by_doi:
            return session_by_doi[art["doi"]]
        if art["pmid"] and art["pmid"] in session_by_pmid:
            return session_by_pmid[art["pmid"]]
        return None

    def _is_known_old(art: dict[str, Any]) -> bool:
        if art["doi"] and art["doi"] in known_dois:
            return True
        if art["pmid"] and art["pmid"] in known_pmids:
            return True
        if art.get("url_goc") and art["url_goc"] in known_urls:
            return True
        return False

    def _register_article(art: dict[str, Any]) -> bool:
        """Trả True nếu thêm bài mới, False nếu trùng hoặc vượt trần."""
        dup = _find_session_dup(art)
        if dup is not None:
            merge_article_records(dup, art)
            if dup["doi"]:
                session_by_doi[dup["doi"]] = dup
            if dup["pmid"]:
                session_by_pmid[dup["pmid"]] = dup
            return False
        if _is_known_old(art):
            return False
        if len(session_articles) >= max_bai:
            return False
        session_articles.append(art)
        if art["doi"]:
            session_by_doi[art["doi"]] = art
        if art["pmid"]:
            session_by_pmid[art["pmid"]] = art
        return True

    # === 1. Europe PMC (lấy trước) ===
    epmc_stopped = False
    if not chi_tap_chi_vn:
        for q in questions:
            if len(session_articles) >= max_bai or epmc_stopped:
                break
            q_ma = q["ma"]
            epmc_q = str(q.get("epmc_query") or "").strip()
            if not epmc_q:
                continue
            try:
                payload = client.search_epmc(epmc_q, tu_ngay, today_str, page_size=page_size)
            except urllib.error.HTTPError as he:
                if he.code in STOP_HTTP_CODES:
                    errors.append(f"Europe PMC trả HTTP {he.code} tại câu `{q_ma}` — dừng Europe PMC đêm nay.")
                    epmc_stopped = True
                    break
                errors.append(f"Europe PMC lỗi HTTP {he.code} tại câu `{q_ma}`.")
                continue
            except Exception as exc:
                errors.append(f"Europe PMC lỗi tại câu `{q_ma}`: {exc}")
                continue

            results = ((payload.get("resultList") or {}).get("result")) if isinstance(payload, dict) else []
            if not isinstance(results, list):
                continue
            for item in results:
                art = parse_epmc_article(item, q_ma)
                if art is None:
                    continue
                if not co_tu_neo_dinh_duong(f"{art['tieu_de']} {art['tom_tat']}", tu_neo):
                    continue
                _register_article(art)
                if len(session_articles) >= max_bai:
                    break

    # === 2. OpenAlex (nguồn thứ 2, lọc trùng chung theo DOI rồi đến PMID) ===
    oa_stopped = False
    if not chi_tap_chi_vn:
        for q in questions:
            if oa_stopped:
                break
            if len(session_articles) >= max_bai:
                break
            q_ma = q["ma"]
            oa_search = str(q.get("openalex_search") or "").strip()
            if not oa_search:
                continue
            try:
                payload = client.search_openalex(oa_search, tu_ngay, today_str, per_page=page_size)
            except urllib.error.HTTPError as he:
                if he.code in STOP_HTTP_CODES:
                    errors.append(f"OpenAlex trả HTTP {he.code} tại câu `{q_ma}` — dừng OpenAlex đêm nay.")
                    oa_stopped = True
                    break
                errors.append(f"OpenAlex lỗi HTTP {he.code} tại câu `{q_ma}`.")
                continue
            except Exception as exc:
                errors.append(f"OpenAlex lỗi tại câu `{q_ma}`: {exc}")
                continue

            results = payload.get("results") if isinstance(payload, dict) else []
            if not isinstance(results, list):
                continue
            for item in results:
                art = parse_openalex_work(item, q_ma)
                if art is None:
                    continue
                if not co_tu_neo_dinh_duong(f"{art['tieu_de']} {art['tom_tat']}", tu_neo):
                    continue
                _register_article(art)
                if len(session_articles) >= max_bai:
                    break

    # === 3. Ghi tệp JSON quốc tế + tải PDF OA nếu đúng giấy phép ===
    pdf_count = 0
    pdf_bytes = 0
    rem_bytes = max(0, remaining_daily_bytes)

    if not kho and session_articles:
        out_root.mkdir(parents=True, exist_ok=True)
        with open(jsonl_path, "a", encoding="utf-8") as jf:
            for art in session_articles:
                stem = clean_filename_stem(art["pmid"], art["doi"], art["tieu_de"])
                year_dir = out_root / str(art["nam"])
                year_dir.mkdir(parents=True, exist_ok=True)
                json_dest = year_dir / f"{stem}.json"
                pdf_rel = ""

                pdf_url = art.get("pdf_url") or ""
                if pdf_url and rem_bytes > 0 and is_allowed_pdf_license(bool(art.get("truy_cap_mo")), art.get("giay_phep")):
                    pdf_dest = year_dir / f"{stem}.pdf"
                    allow_b = min(MAX_FILE_BYTES, rem_bytes)
                    try:
                        sz = client.download_pdf(pdf_url, pdf_dest, allow_b)
                        pdf_count += 1
                        pdf_bytes += sz
                        rem_bytes -= sz
                        pdf_rel = f"nghien_cuu/{art['nam']}/{pdf_dest.name}"
                    except Exception as exc:
                        errors.append(f"Không tải được PDF `{stem}` ({pdf_url}): {exc}")

                record_out = {
                    "tieu_de": art["tieu_de"],
                    "tac_gia": art["tac_gia"][:10],
                    "tap_chi": art["tap_chi"],
                    "nam": art["nam"],
                    "ngay": art["ngay"],
                    "doi": art["doi"],
                    "pmid": art["pmid"],
                    "pmcid": art["pmcid"],
                    "tom_tat": art["tom_tat"],
                    "loai_bai": art["loai_bai"],
                    "thiet_ke": art["thiet_ke"],
                    "ngon_ngu": art["ngon_ngu"],
                    "truy_cap_mo": bool(art["truy_cap_mo"]),
                    "giay_phep": art["giay_phep"],
                    "url_goc": art["url_goc"],
                    "cau_hoi": art["cau_hoi"],
                    "nguon": art["nguon"],
                }
                if pdf_rel:
                    record_out["tep_pdf"] = pdf_rel

                json_dest.write_text(json.dumps(record_out, ensure_ascii=False, indent=2), encoding="utf-8")

                idx_row = {
                    "id": stem,
                    "doi": art["doi"],
                    "pmid": art["pmid"],
                    "pmcid": art["pmcid"],
                    "url_goc": art["url_goc"],
                    "tieu_de": art["tieu_de"],
                    "nam": art["nam"],
                    "ngay": art["ngay"],
                    "thiet_ke": art["thiet_ke"],
                    "nguon": art["nguon"],
                    "cau_hoi": art["cau_hoi"],
                    "duong_drive": f"nghien_cuu/{art['nam']}/{json_dest.name}",
                    "duong_drive_pdf": pdf_rel,
                    "ngay_ghi": today_str,
                }
                jf.write(json.dumps(idx_row, ensure_ascii=False) + "\n")
                if art["doi"]:
                    known_dois.add(art["doi"])
                if art["pmid"]:
                    known_pmids.add(art["pmid"])
                if art["url_goc"]:
                    known_urls.add(art["url_goc"])

    # === 4. Nguồn thứ 3: Tạp chí VN qua cổng OAI-PMH ===
    vn_summary: dict[str, Any] | None = None
    tc_path = tap_chi_vn_path if tap_chi_vn_path is not None else pathlib.Path(__file__).with_name("tap_chi_vn.json")
    if tc_path.exists():
        vn_summary = run_vn_journals(
            goc,
            tc_path,
            questions,
            tu_neo,
            known_dois,
            known_pmids,
            known_urls,
            prev_state,
            today_str=today_str,
            remaining_daily_bytes=rem_bytes,
            max_meta_normal=vn_max_meta,
            max_meta_first_backfill=vn_first_backfill_meta,
            max_pdf=vn_max_pdf,
            kho=kho,
            client=client,
            errors=errors,
        )
        pdf_bytes += vn_summary["bytes_pdf"]

    if not kho:
        goc.mkdir(parents=True, exist_ok=True)
        if not chi_tap_chi_vn:
            prev_state["lan_chay_cuoi"] = today_str
        prev_state["cap_nhat"] = dt.datetime.now().isoformat(timespec="seconds")
        state_path.write_text(json.dumps(prev_state, ensure_ascii=False, indent=2), encoding="utf-8")

    theo_nguon = {"europe_pmc": 0, "openalex": 0, "ca_hai": 0}
    theo_cau_hoi: dict[str, int] = {}
    for art in session_articles:
        ns = set(art.get("nguon") or [])
        if "europe_pmc" in ns:
            theo_nguon["europe_pmc"] += 1
        if "openalex" in ns:
            theo_nguon["openalex"] += 1
        if "europe_pmc" in ns and "openalex" in ns:
            theo_nguon["ca_hai"] += 1
        for q_ma in art.get("cau_hoi") or []:
            theo_cau_hoi[q_ma] = theo_cau_hoi.get(q_ma, 0) + 1

    return {
        "tu_ngay": tu_ngay,
        "den_ngay": today_str,
        "tran_bai": max_bai,
        "chi_tap_chi_vn": chi_tap_chi_vn,
        "so_bai_moi": len(session_articles),
        "so_pdf_tai": pdf_count,
        "bytes_pdf": pdf_bytes,
        "theo_nguon": theo_nguon,
        "theo_cau_hoi": theo_cau_hoi,
        "tap_chi_vn": vn_summary,
        "loi": errors,
        "bai": session_articles,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Đào nghiên cứu khoa học từ Europe PMC + OpenAlex + tạp chí VN OAI-PMH (stdlib-only).")
    p.add_argument("--goc", default="", help="Thư mục dữ liệu bot (mặc định ./kho; --thu tạo thư mục tạm)")
    p.add_argument("--cau-hoi", default=str(pathlib.Path(__file__).with_name("cau_hoi_nghien_cuu.json")))
    p.add_argument("--tap-chi-vn", default=str(pathlib.Path(__file__).with_name("tap_chi_vn.json")))
    p.add_argument("--max-bai", type=int, default=DEFAULT_MAX_ARTICLES, help="Trần bài quốc tế mỗi đêm (mặc định 50)")
    p.add_argument("--vn-max-pdf", type=int, default=DEFAULT_VN_MAX_PDF, help="Trần PDF tạp chí VN mỗi đêm (mặc định 60)")
    p.add_argument("--chi-tap-chi-vn", action="store_true", help="Chỉ chạy phần tạp chí VN OAI-PMH (bỏ qua Europe PMC/OpenAlex)")
    p.add_argument("--tu-ngay", default="", help="Ghi đè ngày bắt đầu lọc (YYYY-MM-DD)")
    p.add_argument("--thu", action="store_true", help="Chạy thử tối đa 5 bài vào thư mục tạm")
    p.add_argument("--kho", action="store_true", help="Chạy khô, không ghi đĩa")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    a = parse_args(argv)
    if a.thu and not a.goc:
        goc = pathlib.Path(tempfile.mkdtemp(prefix="nghien_cuu_thu_"))
    else:
        goc = pathlib.Path(a.goc or "./kho")
    max_bai = min(a.max_bai, 5) if a.thu else a.max_bai
    vn_max_meta = 5 if a.thu else DEFAULT_VN_MAX_META
    vn_max_first = 5 if a.thu else DEFAULT_VN_FIRST_BACKFILL_META
    vn_max_pdf = min(a.vn_max_pdf, 2) if a.thu else a.vn_max_pdf
    summary = run_research(
        goc,
        pathlib.Path(a.cau_hoi),
        max_bai=max_bai,
        kho=a.kho,
        tu_ngay_override=a.tu_ngay,
        tap_chi_vn_path=pathlib.Path(a.tap_chi_vn),
        chi_tap_chi_vn=a.chi_tap_chi_vn,
        vn_max_meta=vn_max_meta,
        vn_first_backfill_meta=vn_max_first,
        vn_max_pdf=vn_max_pdf,
    )
    print(f"=== NGHIEN CUU ({'KHO' if a.kho else ('THU' if a.thu else 'THAT')}) ===")
    print(f"Goc: {goc}")
    for line in format_research_report_section(summary):
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
