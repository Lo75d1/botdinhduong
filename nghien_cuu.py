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
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

EPMC_API_URL = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
OPENALEX_API_URL = "https://api.openalex.org/works"
USER_AGENT = "NutritionResearchArchiver/1.0 (non-commercial automated checker)"

EPMC_DELAY_SEC = 1.0
OPENALEX_DELAY_SEC = 0.55  # <= 2 lần/giây
HTTP_TIMEOUT_SEC = 25
CHUNK_SIZE = 64 * 1024
MAX_FILE_BYTES = 50 * 1024 * 1024
MAX_DAILY_BYTES = 500 * 1024 * 1024
DEFAULT_MAX_ARTICLES = 50
DEFAULT_LOOKBACK_DAYS = 30
STOP_HTTP_CODES = (429, 503)

SSL_CTX = ssl.create_default_context()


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
    """HTTP client tối giản cho Europe PMC và OpenAlex (stdlib-only, giãn cách đúng luật)."""

    def __init__(self, epmc_delay: float = EPMC_DELAY_SEC, openalex_delay: float = OPENALEX_DELAY_SEC) -> None:
        self.epmc_delay = epmc_delay
        self.openalex_delay = openalex_delay
        self._last_ts: dict[str, float] = {}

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


def load_known_research(jsonl_path: pathlib.Path) -> tuple[set[str], set[str]]:
    """Nạp tập DOI và PMID đã có từ nghien_cuu.jsonl."""
    dois: set[str] = set()
    pmids: set[str] = set()
    if not jsonl_path.exists():
        return dois, pmids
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
        if d:
            dois.add(d)
        if p:
            pmids.add(p)
    return dois, pmids


def load_questions(path: pathlib.Path) -> list[dict[str, Any]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError("cau_hoi_nghien_cuu.json phải là mảng JSON")
    return [q for q in raw if isinstance(q, dict) and q.get("ma")]


def format_research_report_section(summary: dict[str, Any]) -> list[str]:
    """Định dạng phần `## Nghiên cứu` để ghép vào bản tin đêm."""
    lines = [
        "## Nghiên cứu",
        f"- **Khoảng ngày lọc:** `{summary['tu_ngay']}` → `{summary['den_ngay']}`",
        f"- **Bài mới:** {summary['so_bai_moi']} (trần {summary['tran_bai']}/đêm) | **PDF OA tải về:** {summary['so_pdf_tai']} ({summary['bytes_pdf'] / (1024 * 1024):.2f} MB)",
        f"- **Theo nguồn:** Europe PMC: {summary['theo_nguon'].get('europe_pmc', 0)} | OpenAlex: {summary['theo_nguon'].get('openalex', 0)} | Có ở cả 2 nguồn: {summary['theo_nguon'].get('ca_hai', 0)}",
    ]
    if summary.get("theo_cau_hoi"):
        parts = [f"`{k}`: {v}" for k, v in sorted(summary["theo_cau_hoi"].items())]
        lines.append("- **Theo câu hỏi:** " + ", ".join(parts))
    if summary.get("loi"):
        lines.append("- **Lỗi / dừng sớm:**")
        for err in summary["loi"]:
            lines.append(f"  - {err}")
    else:
        lines.append("- **Lỗi:** *(Không có)*")
    return lines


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
) -> dict[str, Any]:
    """Chạy 1 lượt đào nghiên cứu Europe PMC -> OpenAlex, lọc trùng DOI/PMID, lưu JSON + PDF OA."""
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

    questions = load_questions(cau_hoi_path)
    known_dois, known_pmids = load_known_research(jsonl_path)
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
            _register_article(art)
            if len(session_articles) >= max_bai:
                break

    # === 2. OpenAlex (nguồn thứ 2, lọc trùng chung theo DOI rồi đến PMID) ===
    oa_stopped = False
    for q in questions:
        if oa_stopped:
            break
        # Nếu đã đầy trần 50, chỉ dừng khi không cần bổ sung thêm bài mới; tuy nhiên
        # để không gọi thừa API khi đã đạt trần chung, ta dừng luôn OpenAlex.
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
            _register_article(art)
            if len(session_articles) >= max_bai:
                break

    # === 3. Ghi tệp JSON + tải PDF OA nếu đúng giấy phép ===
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

    if not kho:
        goc.mkdir(parents=True, exist_ok=True)
        state_path.write_text(
            json.dumps({"lan_chay_cuoi": today_str, "cap_nhat": dt.datetime.now().isoformat(timespec="seconds")}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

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
        "so_bai_moi": len(session_articles),
        "so_pdf_tai": pdf_count,
        "bytes_pdf": pdf_bytes,
        "theo_nguon": theo_nguon,
        "theo_cau_hoi": theo_cau_hoi,
        "loi": errors,
        "bai": session_articles,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Đào nghiên cứu khoa học từ Europe PMC + OpenAlex (stdlib-only).")
    p.add_argument("--goc", default="", help="Thư mục dữ liệu bot (mặc định ./kho; --thu tạo thư mục tạm)")
    p.add_argument("--cau-hoi", default=str(pathlib.Path(__file__).with_name("cau_hoi_nghien_cuu.json")))
    p.add_argument("--max-bai", type=int, default=DEFAULT_MAX_ARTICLES, help="Trần bài mới mỗi đêm (mặc định 50)")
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
    summary = run_research(goc, pathlib.Path(a.cau_hoi), max_bai=max_bai, kho=a.kho, tu_ngay_override=a.tu_ngay)
    print(f"=== NGHIEN CUU ({'KHO' if a.kho else ('THU' if a.thu else 'THAT')}) ===")
    print(f"Goc: {goc}")
    for line in format_research_report_section(summary):
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
