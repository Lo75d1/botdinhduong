#!/usr/bin/env python3
"""
Bot đào tài liệu gốc định kỳ cho server 2598 (chỉ dùng thư viện chuẩn Python 3).
Kế hoạch: cong_ty/ke_hoach/20261216-dao-du-lieu.md (mục 7.2 & 7.6).

Luật an toàn server:
- Chạy qua systemd-run: MemoryMax=256M, CPUQuota=25%, nice -n 19, ionice -c3.
- Tối đa 60 phút/lượt (ngưỡng dừng mềm 58 phút để kịp ghi báo cáo).
- Đĩa trống < 8 GB -> ngừng tải, chỉ ghi cảnh báo.
- Thư mục cho_day > 1 GB -> ngừng tải.
- Mỗi tệp <= 50 MB; mỗi ngày <= 500 MB (tính gộp dung lượng đã có trong cho_day/<hôm nay>/).
- Tôn trọng robots.txt; giãn cách 5 giây/tên miền; gặp 403/429/503 ngưng cả tên miền trong lượt.
- Chống tải trùng 2 lớp: bỏ qua URL đã có trước khi tải + đối chiếu SHA-256 sau khi tải.
- Lưu ý --thu: mặc định tạo thư mục tạm mới mỗi lượt; truyền thêm --goc <thư_mục> nếu muốn
  chạy nhiều lượt liên tiếp trên cùng thư mục để kiểm chống trùng.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import pathlib
import re
import shutil
import socket
import ssl
import sys
import tempfile
import time
import tracemalloc
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
import xml.etree.ElementTree as ET
from html.parser import HTMLParser

# === Giới hạn an toàn server (cứng) ===
MIN_DISK_FREE_BYTES = 8 * 1024 * 1024 * 1024     # 8 GB
MAX_QUEUE_DIR_BYTES = 1 * 1024 * 1024 * 1024     # 1 GB
MAX_FILE_BYTES = 50 * 1024 * 1024                # 50 MB
MAX_DAILY_BYTES = 500 * 1024 * 1024              # 500 MB / ngày
DOMAIN_DELAY_SEC = 5.0                           # 5s / domain
HTTP_TIMEOUT_SEC = 20
CHUNK_SIZE = 64 * 1024                           # 64 KB stream chunk
MAX_HTML_BYTES = 2 * 1024 * 1024                 # 2 MB cap for HTML/RSS page
ALLOWED_EXTS = (".pdf", ".docx", ".xlsx", ".doc", ".xls")
STOP_DOMAIN_HTTP_CODES = (403, 429, 503)
USER_AGENT = "NutritionDocArchiver/1.0 (respectful automated checker)"

# SSL context tương thích cổng nhà nước VN (legacy DH keys)
SSL_CTX = ssl.create_default_context()
try:
    SSL_CTX.set_ciphers("DEFAULT@SECLEVEL=1")
except ssl.SSLError:
    pass


class LinkExtractor(HTMLParser):
    """Trích các liên kết tài liệu (pdf/docx/xlsx) kèm nhãn neo từ HTML."""

    def __init__(self) -> None:
        super().__init__()
        self.links: list[tuple[str, str]] = []
        self._cur_href: str | None = None
        self._cur_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "a":
            href = dict(attrs).get("href")
            if href:
                self._cur_href = href.strip()
                self._cur_text = []

    def handle_data(self, data: str) -> None:
        if self._cur_href is not None:
            self._cur_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "a" and self._cur_href is not None:
            label = re.sub(r"\s+", " ", "".join(self._cur_text)).strip()
            self.links.append((self._cur_href, label))
            self._cur_href = None
            self._cur_text = []


def dir_size_bytes(path: pathlib.Path) -> int:
    if not path.exists():
        return 0
    total = 0
    for root, _, files in os.walk(path):
        for fn in files:
            try:
                total += (pathlib.Path(root) / fn).stat().st_size
            except OSError:
                pass
    return total


def disk_free_bytes(path: pathlib.Path) -> int:
    target = path if path.exists() else path.parent
    while not target.exists() and target != target.parent:
        target = target.parent
    return shutil.disk_usage(target).free


def slugify(text: str, max_len: int = 80) -> str:
    s = re.sub(r"[^a-zA-Z0-9._-]+", "-", text.strip())
    s = re.sub(r"-{2,}", "-", s).strip("-.")
    return (s or "tai-lieu")[:max_len]


def normalize_url(url: str) -> str:
    return (url or "").strip()


def domain_of(url: str) -> str:
    return urllib.parse.urlparse(url).netloc.lower()


def is_doc_url(url: str) -> tuple[bool, str]:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return False, ""
    low_path = parsed.path.lower()
    for ext in ALLOWED_EXTS:
        if low_path.endswith(ext):
            return True, ext
    return False, ""


def verify_magic_bytes(header: bytes, ext: str) -> bool:
    """Chặn trang HTML lỗi giả danh đuôi .pdf / .docx / .xlsx."""
    if ext == ".pdf":
        return header.startswith(b"%PDF")
    if ext in (".docx", ".xlsx"):
        return header.startswith(b"PK\x03\x04")
    if ext in (".doc", ".xls"):
        return header.startswith(b"\xd0\xcf\x11\xe0")
    return True


def peak_rss_mb() -> float:
    """Đo RAM đỉnh tiến trình (Linux: ru_maxrss KB; Windows: GetProcessMemoryInfo)."""
    try:
        import resource  # Linux / Unix
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0
    except Exception:
        pass
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD),
                    ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            pmc = PROCESS_MEMORY_COUNTERS()
            pmc.cb = ctypes.sizeof(pmc)
            hproc = ctypes.windll.kernel32.GetCurrentProcess()
            if ctypes.windll.psapi.GetProcessMemoryInfo(hproc, ctypes.byref(pmc), pmc.cb):
                return pmc.PeakWorkingSetSize / (1024.0 * 1024.0)
        except Exception:
            pass
    if tracemalloc.is_tracing():
        _, peak = tracemalloc.get_traced_memory()
        return peak / (1024.0 * 1024.0)
    return 0.0


class DomainBlockedError(Exception):
    """Phát sinh khi tên miền đã bị đánh dấu 403/429/503 trong lượt chạy."""

    def __init__(self, domain: str, code: int) -> None:
        super().__init__(f"Tên miền {domain} đã bị ngưng trong lượt (HTTP {code})")
        self.domain = domain
        self.code = code


class PoliteClient:
    """HTTP client tôn trọng robots.txt, giãn cách 5s/tên miền, ngưng cả tên miền khi gặp 403/429/503."""

    def __init__(self, delay_sec: float = DOMAIN_DELAY_SEC) -> None:
        self.delay_sec = delay_sec
        self._last_ts: dict[str, float] = {}
        self._robots: dict[str, urllib.robotparser.RobotFileParser | None] = {}
        self.blocked_domains: dict[str, int] = {}

    def is_domain_blocked(self, url: str) -> int | None:
        return self.blocked_domains.get(domain_of(url))

    def mark_domain_blocked(self, url: str, code: int) -> None:
        dom = domain_of(url)
        if dom and dom not in self.blocked_domains:
            self.blocked_domains[dom] = code

    def _check_blocked(self, url: str) -> None:
        code = self.is_domain_blocked(url)
        if code is not None:
            raise DomainBlockedError(domain_of(url), code)

    def _wait_domain(self, url: str) -> None:
        dom = domain_of(url)
        now = time.monotonic()
        prev = self._last_ts.get(dom)
        if prev is not None:
            wait = self.delay_sec - (now - prev)
            if wait > 0:
                time.sleep(wait)
        self._last_ts[dom] = time.monotonic()

    def allowed_by_robots(self, url: str) -> bool:
        self._check_blocked(url)
        parsed = urllib.parse.urlparse(url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        if origin not in self._robots:
            rp = urllib.robotparser.RobotFileParser()
            robots_url = f"{origin}/robots.txt"
            try:
                self._wait_domain(robots_url)
                req = urllib.request.Request(robots_url, headers={"User-Agent": USER_AGENT})
                with urllib.request.urlopen(req, timeout=10, context=SSL_CTX) as resp:
                    raw = resp.read(256 * 1024).decode("utf-8", errors="replace")
                rp.parse(raw.splitlines())
                self._robots[origin] = rp
            except Exception:
                self._robots[origin] = None
        rp = self._robots.get(origin)
        if rp is None:
            return True
        try:
            return rp.can_fetch(USER_AGENT, url)
        except Exception:
            return True

    def fetch_text(self, url: str) -> tuple[str, bytes]:
        self._check_blocked(url)
        self._wait_domain(url)
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SEC, context=SSL_CTX) as resp:
                final_url = resp.geturl()
                data = resp.read(MAX_HTML_BYTES)
                return final_url, data
        except urllib.error.HTTPError as he:
            if he.code in STOP_DOMAIN_HTTP_CODES:
                self.mark_domain_blocked(url, he.code)
            raise

    def stream_download(self, url: str, dest: pathlib.Path, max_bytes: int, ext: str) -> tuple[str, int, str]:
        """Tải stream từng chunk 64KB, tính SHA-256 trên đường truyền, kiểm magic bytes & giới hạn kích thước."""
        self._check_blocked(url)
        self._wait_domain(url)
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            resp_cm = urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SEC + 15, context=SSL_CTX)
        except urllib.error.HTTPError as he:
            if he.code in STOP_DOMAIN_HTTP_CODES:
                self.mark_domain_blocked(url, he.code)
            raise

        with resp_cm as resp:
            final_url = resp.geturl()
            cl = resp.headers.get("Content-Length")
            if cl and cl.isdigit() and int(cl) > max_bytes:
                raise ValueError(f"Vượt trần dung lượng ({int(cl)} > {max_bytes})")

            hasher = hashlib.sha256()
            total = 0
            checked_magic = False
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = dest.with_suffix(dest.suffix + ".part")
            try:
                with open(tmp_path, "wb") as fout:
                    while True:
                        chunk = resp.read(CHUNK_SIZE)
                        if not chunk:
                            break
                        if not checked_magic:
                            if not verify_magic_bytes(chunk[:16], ext):
                                raise ValueError(f"Nội dung không khớp định dạng {ext} (nghi trang HTML lỗi)")
                            checked_magic = True
                        total += len(chunk)
                        if total > max_bytes:
                            raise ValueError(f"Vượt trần {max_bytes // (1024 * 1024)} MB khi tải")
                        hasher.update(chunk)
                        fout.write(chunk)
                if total == 0:
                    raise ValueError("Tệp rỗng (0 byte)")
                os.replace(tmp_path, dest)
                return final_url, total, hasher.hexdigest()
            except Exception:
                if tmp_path.exists():
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass
                raise


def url_quet(s: dict) -> str:
    """Trang để quét: ưu tiên trang văn bản (có link tệp); không có mới dùng RSS (sổ ghi trường `rss`)."""
    for k in ("url_van_ban", "rss", "url_rss"):
        u = str(s.get(k) or "").strip()
        if u.startswith(("http://", "https://")):
            return u
    return ""


def parse_country_filter(raw: str) -> set[str]:
    """Tách chuỗi mã nước dạng 'VN,INTL' thành tập chữ hoa."""
    if not raw:
        return set()
    return {part.strip().upper() for part in raw.split(",") if part.strip()}


def classify_fetch_error(exc: Exception) -> str:
    """Phân loại lỗi mở trang thành nhãn ngắn gọn cho bảng --kho."""
    if isinstance(exc, DomainBlockedError):
        return f"HTTP {exc.code}"
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP {exc.code}"
    if isinstance(exc, ssl.SSLError):
        return "lỗi SSL"
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return "hết giờ"
    if isinstance(exc, urllib.error.URLError):
        reason = exc.reason
        if isinstance(reason, ssl.SSLError):
            return "lỗi SSL"
        if isinstance(reason, (TimeoutError, socket.timeout)):
            return "hết giờ"
        low = str(reason).lower()
        if "ssl" in low or "certificate" in low or "handshake" in low:
            return "lỗi SSL"
        if "timed out" in low or "timeout" in low:
            return "hết giờ"
        return f"lỗi kết nối ({str(reason)[:45]})"
    low = str(exc).lower()
    if "ssl" in low or "certificate" in low:
        return "lỗi SSL"
    if "timed out" in low or "timeout" in low:
        return "hết giờ"
    return f"lỗi ({type(exc).__name__})"


def load_eligible_sources(
    so_nguon_path: pathlib.Path,
    nuoc: set[str] | None = None,
    bo_nuoc: set[str] | None = None,
) -> list[dict]:
    raw = json.loads(so_nguon_path.read_text(encoding="utf-8"))
    items = raw["nguon"] if isinstance(raw, dict) and "nguon" in raw else raw
    eligible = []
    for s in items:
        if s.get("mo_duoc") is True and s.get("chan_bot") is False and s.get("cap") in ("A", "B", "C"):
            src_nuoc = str(s.get("nuoc") or "").strip().upper()
            if nuoc and src_nuoc not in nuoc:
                continue
            if bo_nuoc and src_nuoc in bo_nuoc:
                continue
            url_check = url_quet(s)
            if url_check.startswith(("http://", "https://")):
                eligible.append(s)
    eligible.sort(key=lambda x: (x.get("uu_tien", 9), x.get("ma", "")))
    return eligible


def load_known_state(page_state: dict, *jsonl_paths: pathlib.Path | None) -> tuple[set[str], set[str]]:
    """Nạp tập SHA-256 và tập URL đã tải từ các mục lục và trang_thai_trang.json."""
    hashes: set[str] = set()
    urls: set[str] = set()

    for p in jsonl_paths:
        if not p or not p.exists():
            continue
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            h = obj.get("sha256")
            if h:
                hashes.add(h)
            for k in ("url_tai", "url_goc"):
                u = normalize_url(obj.get(k) or "")
                if u:
                    urls.add(u)

    # Nạp danh sách URL đã tải lưu trong trang_thai_trang.json
    for u in page_state.get("_da_tai_url") or []:
        nu = normalize_url(u)
        if nu:
            urls.add(nu)
    for k, v in page_state.items():
        if k.startswith("_") or not isinstance(v, dict):
            continue
        for u in v.get("da_tai_url") or []:
            nu = normalize_url(u)
            if nu:
                urls.add(nu)

    return hashes, urls


def extract_candidates(source_url: str, final_url: str, raw_bytes: bytes, max_per_source: int = 8) -> list[tuple[str, str, str]]:
    """Trả về danh sách (doc_url, ext, label) từ RSS/Atom hoặc trang HTML."""
    found: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    text = raw_bytes.decode("utf-8", errors="replace")

    stripped = text.lstrip()
    if stripped.startswith("<?xml") or "<rss" in stripped[:400].lower() or "<feed" in stripped[:400].lower():
        try:
            root = ET.fromstring(raw_bytes)
            for item in root.findall(".//item") + root.findall(".//{http://www.w3.org/2005/Atom}entry"):
                title = (
                    item.findtext("title")
                    or item.findtext("{http://www.w3.org/2005/Atom}title")
                    or ""
                ).strip()
                link = (item.findtext("link") or "").strip()
                if not link:
                    l_el = item.find("{http://www.w3.org/2005/Atom}link")
                    if l_el is not None:
                        link = (l_el.attrib.get("href") or "").strip()
                if link:
                    full = urllib.parse.urljoin(final_url, link)
                    ok, ext = is_doc_url(full)
                    if ok and full not in seen:
                        seen.add(full)
                        found.append((full, ext, title))
            if found:
                return found[:max_per_source]
        except ET.ParseError:
            pass

    parser = LinkExtractor()
    try:
        parser.feed(text)
    except Exception:
        pass
    for href, label in parser.links:
        full = urllib.parse.urljoin(final_url, href)
        ok, ext = is_doc_url(full)
        if ok and full not in seen:
            seen.add(full)
            found.append((full, ext, label))
            if len(found) >= max_per_source:
                break
    return found


def cap_nhat_muc_luc_sau_ocr(
    muc_luc_path: pathlib.Path,
    ocr_json_path: pathlib.Path,
    goc: pathlib.Path,
) -> int:
    """Cập nhật so_trang, co_chu (true/false/'ocr') và duong_drive cho mục lục sau bước OCR."""
    if not muc_luc_path.exists() or not ocr_json_path.exists():
        return 0
    kj = json.loads(ocr_json_path.read_text(encoding="utf-8"))
    so_trang_map: dict[str, int] = {}
    co_chu_map: dict[str, bool | str] = {}

    def _norm_key(p: str) -> str:
        try:
            return pathlib.Path(p).resolve().relative_to(goc.resolve()).as_posix()
        except Exception:
            return pathlib.Path(p).as_posix()

    for raw_p, n in (kj.get("so_trang") or {}).items():
        if isinstance(n, int):
            so_trang_map[_norm_key(raw_p)] = n
            so_trang_map[pathlib.Path(raw_p).name] = n

    for raw_p in kj.get("trich_chu") or []:
        co_chu_map[_norm_key(raw_p)] = True
        co_chu_map[pathlib.Path(raw_p).name] = True
    for item in kj.get("ocr") or []:
        if isinstance(item, dict) and item.get("tep"):
            k = _norm_key(item["tep"])
            co_chu_map[k] = "ocr"
            co_chu_map[pathlib.Path(item["tep"]).name] = "ocr"
            if isinstance(item.get("trang"), int):
                so_trang_map[k] = item["trang"]
                so_trang_map[pathlib.Path(item["tep"]).name] = item["trang"]
    for raw_p in kj.get("chua_ocr") or []:
        co_chu_map[_norm_key(raw_p)] = False
        co_chu_map[pathlib.Path(raw_p).name] = False

    updated = 0
    out_lines: list[str] = []
    for line in muc_luc_path.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except json.JSONDecodeError:
            out_lines.append(line)
            continue

        tep = str(obj.get("tep") or "").replace("\\", "/")
        if tep.startswith("cho_day/") and not obj.get("duong_drive"):
            obj["duong_drive"] = "tai_lieu/" + tep[len("cho_day/"):]
            updated += 1

        fname = pathlib.Path(tep).name if tep else ""
        if tep in so_trang_map:
            obj["so_trang"] = so_trang_map[tep]
            updated += 1
        elif fname and fname in so_trang_map and obj.get("so_trang") is None:
            obj["so_trang"] = so_trang_map[fname]
            updated += 1

        if tep in co_chu_map:
            obj["co_chu"] = co_chu_map[tep]
            updated += 1
        elif fname and fname in co_chu_map and "co_chu" not in obj:
            obj["co_chu"] = co_chu_map[fname]
            updated += 1

        out_lines.append(json.dumps(obj, ensure_ascii=False))

    muc_luc_path.write_text("\n".join(out_lines) + ("\n" if out_lines else ""), encoding="utf-8")
    return updated


def write_daily_report(
    bao_cao_dir: pathlib.Path,
    today: str,
    mode: str,
    goc: pathlib.Path,
    eligible_count: int,
    scanned_sources: int,
    new_docs: list[dict],
    downloaded_session: int,
    downloaded_today_total: int,
    skipped_known_urls: int,
    elapsed: float,
    ram_mb: float,
    warnings_list: list[str],
    errors_list: list[tuple[str, str]],
    research_summary: dict | None = None,
) -> pathlib.Path:
    bao_cao_dir.mkdir(parents=True, exist_ok=True)
    cho_day = goc / "cho_day"
    lines = [
        f"# Bản tin bot đào tài liệu — {today}",
        "",
        f"- **Chế độ:** `{mode}`",
        f"- **Thư mục gốc:** `{goc}`",
        f"- **Nguồn đủ điều kiện trong sổ:** {eligible_count} | **Đã quét:** {scanned_sources}",
        f"- **Tệp mới tải:** {len(new_docs)} ({downloaded_session / (1024*1024):.2f} MB lượt này; tổng hôm nay {downloaded_today_total / (1024*1024):.2f} MB)",
        f"- **Bỏ qua trước khi tải (URL đã có):** {skipped_known_urls}",
        f"- **Thời gian chạy:** {elapsed:.1f} giây | **RAM đỉnh:** {ram_mb:.1f} MB",
        f"- **Đĩa còn trống:** {disk_free_bytes(goc) / (1024**3):.2f} GB | **Hàng chờ `cho_day`:** {dir_size_bytes(cho_day) / (1024**2):.2f} MB",
        "",
    ]
    if warnings_list:
        lines.append("## Cảnh báo")
        for w in warnings_list:
            lines.append(f"- {w}")
        lines.append("")
    lines.append("## Tệp mới tải")
    if new_docs:
        for d in new_docs:
            lines.append(
                f"- [{d['cap']}] `{d['ma_nguon']}` — **{d['tieu_de']}** ({d['kich_thuoc']/1024:.1f} KB) — {d['url_tai']}"
            )
    else:
        lines.append("- *(Không có tệp mới)*")
    lines.append("")
    lines.append("## Nguồn lỗi / bỏ qua")
    if errors_list:
        for ma, err in errors_list:
            lines.append(f"- `{ma}`: {err}")
    else:
        lines.append("- *(Không có lỗi)*")
    if research_summary is not None:
        import nghien_cuu as nc_mod
        lines.append("")
        lines.extend(nc_mod.format_research_report_section(research_summary))
    out_p = bao_cao_dir / f"{today}.md"
    out_p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out_p


def run_bot(args: argparse.Namespace, client: PoliteClient | None = None) -> int:
    if args.thu or args.kho:
        tracemalloc.start()
    t0 = time.monotonic()
    today = dt.date.today().isoformat()
    mode = "--kho" if args.kho else ("--thu" if args.thu else "chạy thật")

    if args.thu and not args.goc:
        goc = pathlib.Path(tempfile.mkdtemp(prefix="dao_tai_lieu_thu_"))
    else:
        goc = pathlib.Path(args.goc or "/opt/dao_tai_lieu")

    cho_day = goc / "cho_day"
    cho_day_today = cho_day / today
    muc_luc_path = goc / "muc_luc_server.jsonl"
    state_path = goc / "trang_thai_trang.json"
    bao_cao_dir = goc / "bao_cao"

    # Kiểm tra tệp cấu hình bắt buộc trước khi chạy
    so_nguon_path = pathlib.Path(args.so_nguon)
    muc_luc_goc_path = pathlib.Path(args.muc_luc_goc) if args.muc_luc_goc else None
    missing_warnings: list[str] = []
    if not so_nguon_path.exists():
        missing_warnings.append(f"Thiếu tệp sổ nguồn bắt buộc: `{so_nguon_path}` (chép lên server ở đợt 3h).")
    if muc_luc_goc_path and not muc_luc_goc_path.exists():
        missing_warnings.append(f"Thiếu tệp mục lục gốc chống trùng: `{muc_luc_goc_path}` (chép lên server ở đợt 3h).")

    if missing_warnings:
        for w in missing_warnings:
            print(f"CANH BAO: {w}", file=sys.stderr)
        if not args.kho:
            write_daily_report(
                bao_cao_dir, today, mode, goc, 0, 0, [], 0, 0, 0,
                time.monotonic() - t0, peak_rss_mb(), missing_warnings, []
            )
        return 2

    if not args.kho:
        cho_day_today.mkdir(parents=True, exist_ok=True)
        bao_cao_dir.mkdir(parents=True, exist_ok=True)

    nuoc_filter = parse_country_filter(getattr(args, "nuoc", ""))
    bo_nuoc_filter = parse_country_filter(getattr(args, "bo_nuoc", ""))
    eligible = load_eligible_sources(so_nguon_path, nuoc=nuoc_filter or None, bo_nuoc=bo_nuoc_filter or None)
    limit_sources = args.so_nguon_toi_da if args.so_nguon_toi_da else (5 if args.thu else len(eligible))
    targets = eligible[:limit_sources]

    page_state: dict = {}
    if state_path.exists():
        try:
            page_state = json.loads(state_path.read_text(encoding="utf-8"))
        except Exception:
            page_state = {}

    known_hashes, known_urls = load_known_state(page_state, muc_luc_path, muc_luc_goc_path)
    if client is None:
        client = PoliteClient(delay_sec=args.delay)

    soft_deadline = t0 + max(1.0, (args.max_phut - 2.0)) * 60.0 if args.max_phut > 3 else t0 + args.max_phut * 60.0

    warnings_list: list[str] = []
    errors_list: list[tuple[str, str]] = []
    reported_blocked_domains: set[str] = set()
    new_docs: list[dict] = []
    dry_candidates: list[tuple[str, str, str]] = []
    dry_source_rows: list[tuple[str, str, str, int]] = []

    # Cộng sẵn dung lượng đã tải trong cho_day/<hôm nay>/ để trần 500 MB đúng nghĩa "mỗi ngày"
    already_today_bytes = dir_size_bytes(cho_day_today)
    downloaded_session = 0
    downloaded_today = already_today_bytes
    skipped_known_urls = 0
    scanned_sources = 0
    stopped_reason = ""

    free_b = disk_free_bytes(goc)
    queue_b = dir_size_bytes(cho_day)
    if free_b < MIN_DISK_FREE_BYTES:
        warnings_list.append(f"Đĩa còn trống {free_b / (1024**3):.2f} GB (< 8 GB) — NGỪNG TẢI.")
        stopped_reason = "disk_low"
    elif queue_b > MAX_QUEUE_DIR_BYTES:
        warnings_list.append(f"Thư mục cho_day đang {queue_b / (1024**3):.2f} GB (> 1 GB) — NGỪNG TẢI.")
        stopped_reason = "queue_full"
    elif downloaded_today >= MAX_DAILY_BYTES:
        warnings_list.append(f"Đã chạm trần 500 MB/ngày ({downloaded_today / (1024**2):.1f} MB trong cho_day/{today}) — NGỪNG TẢI.")
        stopped_reason = "daily_cap"

    chi_tap_chi_vn = bool(getattr(args, "chi_tap_chi_vn", False))
    if not stopped_reason and not chi_tap_chi_vn:
        for src in targets:
            if time.monotonic() >= soft_deadline:
                stopped_reason = f"Chạm ngưỡng thời gian {args.max_phut} phút"
                warnings_list.append(stopped_reason)
                break
            if downloaded_today >= MAX_DAILY_BYTES:
                stopped_reason = "Chạm trần 500 MB/ngày"
                warnings_list.append(stopped_reason)
                break
            if disk_free_bytes(goc) < MIN_DISK_FREE_BYTES:
                stopped_reason = "Đĩa trống xuống dưới 8 GB giữa chừng"
                warnings_list.append(stopped_reason)
                break
            if dir_size_bytes(cho_day) > MAX_QUEUE_DIR_BYTES:
                stopped_reason = "Thư mục cho_day vượt 1 GB giữa chừng"
                warnings_list.append(stopped_reason)
                break

            ma = src["ma"]
            src_nuoc = str(src.get("nuoc") or "").strip().upper() or "-"
            check_url = url_quet(src)
            dom = domain_of(check_url)
            blocked_code = client.is_domain_blocked(check_url)
            if blocked_code is not None:
                if args.kho:
                    dry_source_rows.append((ma, src_nuoc, f"HTTP {blocked_code}", 0))
                continue

            scanned_sources += 1
            try:
                if not client.allowed_by_robots(check_url):
                    errors_list.append((ma, f"robots.txt cấm truy cập {check_url}"))
                    if args.kho:
                        dry_source_rows.append((ma, src_nuoc, "robots cấm", 0))
                    continue
                final_url, raw_page = client.fetch_text(check_url)
            except DomainBlockedError as dbe:
                if args.kho:
                    dry_source_rows.append((ma, src_nuoc, f"HTTP {dbe.code}", 0))
                continue
            except urllib.error.HTTPError as he:
                if he.code in STOP_DOMAIN_HTTP_CODES:
                    if dom not in reported_blocked_domains:
                        reported_blocked_domains.add(dom)
                        errors_list.append((ma, f"HTTP {he.code} tại {dom} — ngưng toàn bộ tên miền này trong lượt."))
                else:
                    errors_list.append((ma, f"Lỗi mở trang ({check_url}): {he}"))
                if args.kho:
                    dry_source_rows.append((ma, src_nuoc, f"HTTP {he.code}", 0))
                continue
            except Exception as exc:
                errors_list.append((ma, f"Lỗi mở trang ({check_url}): {exc}"))
                if args.kho:
                    dry_source_rows.append((ma, src_nuoc, classify_fetch_error(exc), 0))
                continue

            norm_hash = hashlib.sha256(re.sub(rb"\s+", b" ", raw_page)).hexdigest()
            prev_entry = page_state.get(ma) if isinstance(page_state.get(ma), dict) else {}
            prev_hash = prev_entry.get("sha256")
            page_changed = (prev_hash != norm_hash)

            if not args.kho:
                prev_urls = list(prev_entry.get("da_tai_url") or [])
                page_state[ma] = {
                    "url": final_url,
                    "sha256": norm_hash,
                    "lan_quet": dt.datetime.now().isoformat(timespec="seconds"),
                    "da_tai_url": prev_urls,
                }

            if not args.kho and not page_changed and not args.ep_quet:
                continue

            candidates = extract_candidates(check_url, final_url, raw_page, max_per_source=args.tep_moi_nguon)
            if args.kho:
                dry_source_rows.append((ma, src_nuoc, "vào được", len(candidates)))
            for doc_url, ext, label in candidates:
                norm_doc_url = normalize_url(doc_url)
                # Lớp chặn 1: bỏ qua ngay URL đã có trước khi gọi mạng
                if norm_doc_url in known_urls:
                    skipped_known_urls += 1
                    continue

                if args.kho:
                    dry_candidates.append((ma, doc_url, label or pathlib.Path(urllib.parse.urlparse(doc_url).path).name))
                    continue

                if time.monotonic() >= soft_deadline or downloaded_today >= MAX_DAILY_BYTES:
                    break
                doc_dom = domain_of(doc_url)
                if client.is_domain_blocked(doc_url) is not None:
                    continue

                try:
                    if not client.allowed_by_robots(doc_url):
                        errors_list.append((ma, f"robots.txt cấm tải tệp {doc_url}"))
                        continue
                except DomainBlockedError:
                    continue

                raw_name = pathlib.Path(urllib.parse.urlparse(doc_url).path).name
                stem = slugify(pathlib.Path(raw_name).stem)
                fname = f"{today[:4]}-{stem}{ext}"
                dest = cho_day_today / ma / fname
                if dest.exists():
                    short_h = hashlib.sha256(doc_url.encode("utf-8")).hexdigest()[:6]
                    dest = cho_day_today / ma / f"{today[:4]}-{stem}-{short_h}{ext}"

                max_allow = min(MAX_FILE_BYTES, MAX_DAILY_BYTES - downloaded_today)
                try:
                    dl_final, size_b, fhash = client.stream_download(doc_url, dest, max_allow, ext)
                except DomainBlockedError:
                    continue
                except urllib.error.HTTPError as he:
                    if he.code in STOP_DOMAIN_HTTP_CODES:
                        if doc_dom not in reported_blocked_domains:
                            reported_blocked_domains.add(doc_dom)
                            errors_list.append((ma, f"HTTP {he.code} tại {doc_dom} — ngưng toàn bộ tên miền này trong lượt."))
                    else:
                        errors_list.append((ma, f"Lỗi tải {doc_url}: {he}"))
                    continue
                except Exception as de:
                    errors_list.append((ma, f"Lỗi tải {doc_url}: {de}"))
                    continue

                # Ghi nhận URL đã xử lý để không tải lại ở lượt sau (dù trùng SHA-256)
                known_urls.add(norm_doc_url)
                if dl_final:
                    known_urls.add(normalize_url(dl_final))
                if not args.kho and isinstance(page_state.get(ma), dict):
                    u_list = page_state[ma].setdefault("da_tai_url", [])
                    if norm_doc_url not in u_list:
                        u_list.append(norm_doc_url)

                # Lớp chặn 2: đối chiếu SHA-256
                if fhash in known_hashes:
                    try:
                        dest.unlink()
                    except OSError:
                        pass
                    continue

                known_hashes.add(fhash)
                downloaded_session += size_b
                downloaded_today += size_b
                tieu_de = label if len(label) >= 6 else raw_name
                entry = {
                    "id": f"srv_{ma}_{fhash[:10]}",
                    "ma_nguon": ma,
                    "tieu_de": tieu_de,
                    "so_hieu": "",
                    "co_quan": src.get("ten", ""),
                    "ngay_ban_hanh": "",
                    "hieu_luc": "con",
                    "thay_the_boi": None,
                    "thay_the_cho": [],
                    "url_goc": final_url,
                    "url_tai": dl_final,
                    "ngay_ghi": today,
                    "giay_phep": "Tài liệu công khai từ nguồn chính thức trong so_nguon.json",
                    "ngon_ngu": "vi" if src.get("nuoc") == "VN" else "en",
                    "chu_de": src.get("chu_de") or [],
                    "mat_benh": src.get("mat_benh") or [],
                    "cap": src.get("cap", "C"),
                    "doi_tuong": src.get("doi_tuong") or ["toan_dan"],
                    "boi_canh": src.get("boi_canh") or "gia_dinh",
                    "muc_khuyen_cao_goc": "",
                    "can_nguoi_xem": True,
                    "tep": f"cho_day/{today}/{ma}/{dest.name}",
                    "duong_drive": f"tai_lieu/{today}/{ma}/{dest.name}",
                    "so_trang": None,
                    "co_chu": False,
                    "kich_thuoc": size_b,
                    "sha256": fhash,
                    "ghi_chu": "Bot server tự động phát hiện trang đổi & tải mới; cần người xem kiểm tra số hiệu/hiệu lực.",
                }
                with open(muc_luc_path, "a", encoding="utf-8") as mf:
                    mf.write(json.dumps(entry, ensure_ascii=False) + "\n")
                new_docs.append(entry)

    research_summary: dict | None = None
    if getattr(args, "nghien_cuu", False) or chi_tap_chi_vn:
        import nghien_cuu as nc_mod
        cau_hoi_p = pathlib.Path(getattr(args, "cau_hoi", "") or pathlib.Path(__file__).with_name("cau_hoi_nghien_cuu.json"))
        tap_chi_p = pathlib.Path(getattr(args, "tap_chi_vn", "") or pathlib.Path(__file__).with_name("tap_chi_vn.json"))
        max_bai = getattr(args, "max_bai", nc_mod.DEFAULT_MAX_ARTICLES)
        vn_max_meta = nc_mod.DEFAULT_VN_MAX_META
        vn_max_first = nc_mod.DEFAULT_VN_FIRST_BACKFILL_META
        vn_max_pdf = getattr(args, "vn_max_pdf", nc_mod.DEFAULT_VN_MAX_PDF)
        if args.thu:
            max_bai = min(max_bai, 5)
            vn_max_meta = 5
            vn_max_first = 5
            vn_max_pdf = min(vn_max_pdf, 2)
        rem_daily = max(0, MAX_DAILY_BYTES - downloaded_today)
        if cau_hoi_p.exists():
            research_summary = nc_mod.run_research(
                goc,
                cau_hoi_p,
                max_bai=max_bai,
                remaining_daily_bytes=rem_daily,
                kho=args.kho,
                today=today,
                tap_chi_vn_path=tap_chi_p,
                chi_tap_chi_vn=chi_tap_chi_vn,
                vn_max_meta=vn_max_meta,
                vn_first_backfill_meta=vn_max_first,
                vn_max_pdf=vn_max_pdf,
            )
            downloaded_session += research_summary.get("bytes_pdf", 0)
            downloaded_today += research_summary.get("bytes_pdf", 0)
        else:
            warnings_list.append(f"Thiếu tệp câu hỏi nghiên cứu: `{cau_hoi_p}`")

    elapsed = time.monotonic() - t0
    ram_mb = peak_rss_mb()

    if not args.kho:
        state_path.write_text(json.dumps(page_state, ensure_ascii=False, indent=2), encoding="utf-8")
        write_daily_report(
            bao_cao_dir, today, mode, goc, len(eligible), scanned_sources,
            new_docs, downloaded_session, downloaded_today, skipped_known_urls,
            elapsed, ram_mb, warnings_list, errors_list,
            research_summary=research_summary,
        )

    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    print(f"=== BOT DAO TAI LIEU ({'KHO' if args.kho else ('THU' if args.thu else 'THAT')}) ===")
    print(f"Goc: {goc}")
    if nuoc_filter or bo_nuoc_filter:
        print(f"Loc nuoc: nuoc={','.join(sorted(nuoc_filter)) or '-'} | bo_nuoc={','.join(sorted(bo_nuoc_filter)) or '-'}")
    print(f"Nguon du dieu kien: {len(eligible)} | Da quet: {scanned_sources}")
    if args.kho:
        print(f"Ung vien se tai: {len(dry_candidates)} | Bo qua URL da co: {skipped_known_urls}")
        print("")
        print("| ma | nuoc | ket_qua | so_link |")
        print("| --- | --- | --- | ---: |")
        counts: dict[str, int] = {}
        for r_ma, r_nuoc, r_kq, r_cnt in dry_source_rows:
            print(f"| {r_ma} | {r_nuoc} | {r_kq} | {r_cnt} |")
            counts[r_kq] = counts.get(r_kq, 0) + 1
        if counts:
            summary_parts = [f"{k}: {v}" for k, v in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]
            print("")
            print("Tom tat ket qua nguon: " + " | ".join(summary_parts))
        for ma, u, lbl in dry_candidates:
            print(f"  [KHO] {ma}: {lbl[:60]} -> {u}")
    else:
        print(f"Tep moi tai: {len(new_docs)} | Dung luong luot: {downloaded_session / (1024*1024):.2f} MB (hom nay: {downloaded_today / (1024*1024):.2f} MB)")
        print(f"Bo qua truoc khi tai (URL da co): {skipped_known_urls}")
        for d in new_docs:
            print(f"  [MOI] {d['ma_nguon']}: {d['tep']} ({d['kich_thuoc']} B)")
    print(f"Loi: {len(errors_list)} | Canh bao: {len(warnings_list)}")
    for ma, err in errors_list:
        print(f"  [LOI] {ma}: {err}")
    if research_summary is not None:
        import nghien_cuu as nc_mod
        print("")
        for line in nc_mod.format_research_report_section(research_summary):
            print(line)
    print(f"Thoi gian: {elapsed:.1f}s | RAM dinh: {ram_mb:.1f} MB")
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Bot đào tài liệu gốc chạy trên server 2598 (stdlib-only). "
                    "Lưu ý: khi chạy --thu nhiều lượt để kiểm chống trùng, truyền thêm --goc <thư_mục>."
    )
    p.add_argument("--so-nguon", default="so_nguon.json", help="Đường dẫn so_nguon.json")
    p.add_argument("--goc", default="", help="Thư mục dữ liệu bot (mặc định /opt/dao_tai_lieu; --thu dùng thư mục tạm mới)")
    p.add_argument("--muc-luc-goc", default="", help="Đường dẫn muc_luc.jsonl bổ sung để chống trùng URL/SHA-256")
    p.add_argument("--thu", action="store_true", help="Chạy thử 5 nguồn ra thư mục tạm, không đẩy Drive")
    p.add_argument("--kho", action="store_true", help="Dry-run: chỉ liệt kê sẽ tải gì, không ghi đĩa")
    p.add_argument("--so-nguon-toi-da", type=int, default=0, help="Giới hạn số nguồn quét trong 1 lượt")
    p.add_argument("--tep-moi-nguon", type=int, default=5, help="Số tệp tối đa kiểm tra mỗi nguồn (mặc định 5)")
    p.add_argument("--max-phut", type=float, default=60.0, help="Thời gian chạy tối đa (phút, mặc định 60)")
    p.add_argument("--delay", type=float, default=DOMAIN_DELAY_SEC, help="Giãn cách mỗi tên miền (giây, mặc định 5)")
    p.add_argument("--ep-quet", action="store_true", help="Vẫn trích link kể cả khi hash trang chưa đổi")
    p.add_argument("--nuoc", default="", help="Chỉ đào các nước này (vd: VN hoặc VN,INTL; trống = mọi nước)")
    p.add_argument("--bo-nuoc", default="", help="Bỏ qua các nước này (vd: VN; trống = không bỏ)")
    p.add_argument("--nghien-cuu", action="store_true", help="Chạy kèm mô-đun đào nghiên cứu (Europe PMC + OpenAlex + tạp chí VN)")
    p.add_argument("--chi-tap-chi-vn", action="store_true", help="Chỉ chạy phần tạp chí VN OAI-PMH (để chạy độc lập trên server nếu cần)")
    p.add_argument("--cau-hoi", default="", help="Đường dẫn cau_hoi_nghien_cuu.json")
    p.add_argument("--tap-chi-vn", default="", help="Đường dẫn tap_chi_vn.json")
    p.add_argument("--max-bai", type=int, default=50, help="Trần bài nghiên cứu quốc tế mỗi đêm (mặc định 50; --thu tối đa 5)")
    p.add_argument("--vn-max-pdf", type=int, default=60, help="Trần PDF tạp chí VN mỗi đêm (mặc định 60)")
    return p.parse_args(argv)


if __name__ == "__main__":
    raise SystemExit(run_bot(parse_args()))
