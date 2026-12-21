# ==============================================================================
# region : CLI 사용법 (cmd / PowerShell / terminal)
# ==============================================================================
"""
SEC 공시(10-K, 10-Q, 8-K, Form 4 ...)를 PDF로 다운로드하는 CLI.
결과물은 ./output/ 폴더에 저장된다 (--out 으로 변경 가능).

[사전 준비 - 최초 1회]
    pip install -r requirements.txt
    python -m playwright install chromium
    .env 에 DEFAULT_SEC_USER_AGENT="이름 이메일" 설정 (SEC가 요구하는 User-Agent)
      (FINDATA_SEC_USER_AGENT 환경변수가 있으면 그것이 우선)

[명령어 형식]
    python get_sec_filings_data.py [TICKER ...] [FORM] [시작일] [종료일] [--out 폴더]

    - TICKER : 맨 앞에 1개 이상. 숫자 없는 영문 (예: AAPL, BRK.B). 생략 시 AAPL
    - FORM   : 공시 종류 (10-K, 10-Q, 8-K, 4, S-1 ...). 생략 시 10-K
               쉼표로 여러 개 가능: 10-K,10-Q
    - 날짜   : YYYY-MM-DD. 접수일(filing date) 기준, 양끝 포함.
               날짜가 없으면 → 가장 최근 1건만 PDF로
               날짜가 있으면 → 기간 내 전부 (2건 이상이면 ZIP)
    - 티커가 2개 이상이면 → ZIP 1개로 합치고 각 파일명 앞에 "TICKER_" 를 붙인다.
      한 티커가 실패해도 나머지는 계속 받고, 끝에 실패 목록을 보여준다.

[예시]
    python get_sec_filings_data.py                                      # AAPL 최신 10-K
    python get_sec_filings_data.py TSLA                                 # TSLA 최신 10-K
    python get_sec_filings_data.py MSFT 10-Q                            # MSFT 최신 10-Q
    python get_sec_filings_data.py AAPL 10-K 2019-01-01 2024-12-31      # 기간 내 전부 -> ZIP
    python get_sec_filings_data.py TSLA AAPL 10-Q 2020-01-01 2026-06-30 # 두 회사 -> ZIP 1개
    python get_sec_filings_data.py AAPL 4 2020-01-01 2026-06-30         # Form 4 (내부자 거래)
    python get_sec_filings_data.py NVDA 10-K,10-Q 2024-01-01 2025-12-31 # 10-K와 10-Q 함께
    python get_sec_filings_data.py AAPL 10-K --out D:\\filings          # 저장 폴더 지정

[주의]
    - 공시 1건마다 headless Chromium으로 렌더링하므로 기간/티커가 많으면 오래 걸린다.
    - "SEC RATE-LIMITED" 가 뜨면 몇 분 기다렸다가 다시 실행.
    - Jupyter 안이 아니라 터미널에서 실행할 것.
"""
# endregion



# ==============================================================================
# region : Environments and Configs and packages
# ==============================================================================
# This codes always should be copy-and-pasted to the top of any scripts you create, to use any functionality of this project.
# So run this first.
# (주석으로 둔 이유: `from __future__` 앞에는 파일 docstring 하나만 올 수 있어서
#  여기에 문자열 블록을 두면 SyntaxError가 난다.)

from __future__ import annotations

import asyncio
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
import requests
from typing import Any
from pathlib import Path
from urllib.parse import urlparse, unquote
from functools import lru_cache

# Load .env sitting next to this script (DEFAULT_SEC_USER_AGENT, TAVILY_API_KEY, ...)
try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent / ".env")
except ImportError:
    pass

# SEC requires a descriptive User-Agent ("Sample Company AdminContact@email.com").
# Override per-deployment with FINDATA_SEC_USER_AGENT; this is the single source
# of truth for the SEC User-Agent across the project.
_DEFAULT_SEC_USER_AGENT = os.environ.get("DEFAULT_SEC_USER_AGENT")
SEC_USER_AGENT = os.environ.get("FINDATA_SEC_USER_AGENT", _DEFAULT_SEC_USER_AGENT)
HEADERS = {"User-Agent": SEC_USER_AGENT}
# TAVILY_API_KEY = os.environ.get("TAVILY_API_KEY")

# Where the CLI writes its PDFs/ZIPs (override with --out).
OUT_DIR = Path(__file__).resolve().parent / "output"


# constants required by SEC API
REQUEST_DELAY = 0.15
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"
ARCHIVE_URL = "https://data.sec.gov/submissions/{name}"
DOC_URL = "https://www.sec.gov/Archives/edgar/data/{cik_int}/{acc_nodash}/{primary}"
DEFAULT_FORMS = {"10-K", "10-Q"}


# Exit code the subprocess worker uses to signal a SEC rate-limit block, so the
# parent can re-raise SECAccessBlocked instead of a generic RuntimeError.
_WORKER_BLOCKED_CODE = 3
# Hidden CLI flag: the PDF render subprocess is THIS script re-launched as
# ``python get_sec_filings_data.py --_pdf-worker <spec.json>`` (replaces
# finData's separate ``findata/sec/_pdf_worker.py``). Not meant for humans.
_WORKER_FLAG = "--_pdf-worker"
# Phrases that appear only on SEC's rate-limit interstitial, not in real
# filings. Matched against the loaded page's HTML to detect a block.
_SEC_BLOCK_MARKERS = (
    "Undeclared Automated Tool",
    "network of automated tools",
    "declare your traffic",
)


# endregion




# ==============================================================================
# region : Common Utilities and Helper Functions/Classes
# ==============================================================================
"""
This codes always should be copy and pasted to the top of any scripts you create. 
So run this first.
"""



###-------------- Lightweight CIK resolver for the library layer --------------###
@lru_cache(maxsize=1)
def _get_mapper():
    """Lazily load StockMapper once and cache it."""
    from sec_cik_mapper import StockMapper
    return StockMapper()


def lookup_cik(ticker: str) -> tuple[str | None, str | None]:
    """Resolve ticker → (CIK zero-padded, entity_name).

    Returns (None, None) if the ticker is unknown.
    Uses sec_cik_mapper's offline JSON — no network call, no database.
    """
    mapper = _get_mapper()
    cik = mapper.ticker_to_cik.get(ticker.upper())
    if cik:
        return cik, ticker.upper()
    return None, None



###-------------- Helper Functions for SEC API--------------###
def _pad_cik(cik: str) -> str:
    return cik.zfill(10)


def _require_user_agent() -> None:
    """SEC rejects requests without a declared User-Agent — fail early and clearly."""
    if not SEC_USER_AGENT:
        raise RuntimeError(
            "SEC User-Agent is not set. Add DEFAULT_SEC_USER_AGENT=\"Name you@email.com\" "
            "to .env (or set FINDATA_SEC_USER_AGENT)."
        )


def _get_json(url: str) -> dict:
    _require_user_agent()
    resp = requests.get(url, headers=HEADERS, timeout=30)
    resp.raise_for_status()
    time.sleep(REQUEST_DELAY)
    return resp.json()


def _rows_from_recent(cik_padded: str, recent: dict, kept_forms: set[str]) -> list[dict]:
    """Convert a parallel-array recent block into row dicts for the given forms."""
    forms = recent.get("form", [])
    accs = recent.get("accessionNumber", [])
    dates = recent.get("filingDate", [])
    primaries = recent.get("primaryDocument", [])

    cik_int = str(int(cik_padded))
    rows: list[dict] = []
    for i, form in enumerate(forms):
        if form not in kept_forms:
            continue
        acc = accs[i] if i < len(accs) else ""
        date = dates[i] if i < len(dates) else ""
        primary = primaries[i] if i < len(primaries) else ""
        if not (acc and primary):
            continue
        acc_nodash = acc.replace("-", "")
        doc_url = DOC_URL.format(cik_int=cik_int, acc_nodash=acc_nodash, primary=primary)
        index_url = (
            f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany"
            f"&CIK={cik_padded}&type={form}&dateb=&owner=include&count=40"
        )
        rows.append({
            "cik": cik_padded,
            "form_type": form,
            "filing_date": date,
            "title": f"{form} - {date}",
            "index_url": index_url,
            "accession_number": acc,
            "document_url": doc_url,
        })
    return rows


def fetch_and_resolve(
    cik: str,
    count: int = 10,
    include_archive: bool = False,
    forms: set[str] | None = None,
) -> list[dict]:
    """Fetch filing metadata for cik and return up to count rows with
    primary-document URLs already resolved.

    Args:
        cik:             Zero-padded or unpadded CIK.
        count:           Maximum number of rows to return.
        include_archive: When True, also walk filings.files for older archives.
        forms:           Set of form types to keep. Defaults to 10-K, 10-Q.

    Returns rows sorted by filing_date desc, capped to count.
    """
    kept_forms = forms if forms else DEFAULT_FORMS
    cik_padded = _pad_cik(cik)
    try:
        data = _get_json(SUBMISSIONS_URL.format(cik=cik_padded))
    except requests.RequestException as e:
        print(f"  [WARN] submissions.json fetch failed for CIK {cik_padded}: {e}")
        return []

    filings = data.get("filings", {})
    rows = _rows_from_recent(cik_padded, filings.get("recent", {}), kept_forms)

    if include_archive:
        for entry in filings.get("files", []):
            name = entry.get("name")
            if not name:
                continue
            try:
                archive = _get_json(ARCHIVE_URL.format(name=name))
            except requests.RequestException as e:
                print(f"  [WARN] archive fetch failed for {name}: {e}")
                continue
            rows.extend(_rows_from_recent(cik_padded, archive, kept_forms))
            if len(rows) >= count:
                break

    rows.sort(key=lambda r: r["filing_date"], reverse=True)
    print(f"  submissions.json: found {len(rows)} row(s) for CIK {cik_padded} "
          f"forms={sorted(kept_forms)} archive={'on' if include_archive else 'off'}")
    return rows[:count]



###--------------SEC Rate-Limit Exception--------------###
class SECAccessBlocked(RuntimeError):
    """Raised when SEC serves its 'undeclared automated tool' interstitial.

    SEC's rate limiter returns an HTML block page *in place of* the filing when
    it decides traffic looks automated (usually from request volume/bursts, or
    a temporarily flagged IP). Without this, that block page would be silently
    rendered into a PDF — so we detect it and fail loudly instead.
    """



###-------------- Helper Functions for downloading SEC filings as pdf--------------###
def _ensure_playwright():
    """Lazily import Playwright, raising a clear error if missing."""
    try:
        from playwright.sync_api import sync_playwright
        return sync_playwright
    except ImportError:
        raise RuntimeError(
            "Playwright is required for PDF download. "
            "Install it with: pip install 'findata[server]' && python -m playwright install chromium"
        )


def _make_context(browser):
    """Create a browser context with SEC-compliant headers.

    Also aborts all network requests from the browser: rendering is done from
    locally-fetched HTML (set_content), so the browser should never reach out
    to sec.gov — which is what keeps SEC's automated-tool limiter from ever
    seeing browser traffic.
    """
    context = browser.new_context(
        user_agent=SEC_USER_AGENT,
        extra_http_headers={
            "User-Agent": SEC_USER_AGENT,
            "Accept": (
                "text/html,application/xhtml+xml,application/xml;"
                "q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8"
            ),
            "Accept-Language": "en-US,en;q=0.9,ko;q=0.8",
            "Accept-Encoding": "gzip, deflate, br",
            "Connection": "keep-alive",
            "Upgrade-Insecure-Requests": "1",
        },
    )
    # The browser renders local HTML (via set_content) and must never reach the
    # network: any http(s) sub-resource (e.g. an absolute sec.gov image URL)
    # would re-expose us to SEC's rate limiter. Abort every network request;
    # inline assets (data: URIs) and unresolved relatives are unaffected.
    context.route(
        "**/*",
        lambda route: (
            route.abort()
            if route.request.url.startswith(("http://", "https://"))
            else route.continue_()
        ),
    )
    return context


def _pdf_filename_from_url(url: str, index: int) -> str:
    """Derive a human-readable PDF filename from a SEC URL.

    Examples:
        ".../aapl-20240928.htm"  → "aapl-20240928.pdf"
        ".../000032019324000123" → "000032019324000123.pdf"
        (unparseable)           → "filing_001.pdf"
    """
    path = unquote(urlparse(url).path)
    basename = Path(path).stem  # strip extension (.htm, .html, etc.)
    if basename:
        # Sanitize: keep only alphanumerics, hyphens, underscores, dots
        safe = re.sub(r'[^\w\-.]', '_', basename)
        return f"{safe}.pdf"
    return f"filing_{index + 1:03d}.pdf"


def _looks_blocked(html: str) -> bool:
    """True if *html* is SEC's rate-limit interstitial rather than a filing."""
    head = html[:4000]  # the block notice is at the very top of the document
    return any(marker in head for marker in _SEC_BLOCK_MARKERS)


def _fetch_filing_html_by_url(
    url: str,
    max_attempts: int = 3,
    backoff_s: float = 4.0,
) -> str:
    """Download a filing's HTML with the declared SEC User-Agent.

    We fetch with ``requests`` (not the browser) because SEC fingerprints and
    rate-limits headless Chromium far more aggressively than a plain declared
    request — the same reason ``get_filings`` fetches reliably. If SEC serves
    its automated-tool interstitial, retry with exponential backoff, then raise
    :class:`SECAccessBlocked`.
    """
    _require_user_agent()
    for attempt in range(max_attempts):
        resp = requests.get(url, headers=HEADERS, timeout=60)
        resp.raise_for_status()
        html = resp.text
        if not _looks_blocked(html):
            return html
        if attempt < max_attempts - 1:
            time.sleep(backoff_s * (2 ** attempt))

    raise SECAccessBlocked(
        "SEC returned its 'undeclared automated tool' page instead of the "
        f"filing (URL: {url}). Your traffic is temporarily rate-limited. What "
        "helps: set a descriptive FINDATA_SEC_USER_AGENT (e.g. "
        "'YourCompany you@email.com'), wait a few minutes, and avoid fetching "
        "many filings back-to-back."
    )


def _render_single(page, url: str, page_format: str, wait_ms: int) -> bytes:
    """Fetch *url*'s HTML via requests, render it locally, return PDF bytes.

    The browser renders HTML loaded with ``set_content`` — it never navigates
    to sec.gov — so SEC only ever sees the single trusted ``requests`` fetch.
    (Trade-off: images/external assets referenced by relative URLs aren't
    fetched, so the PDF is text-and-layout faithful but may omit some images.)
    """
    html = _fetch_filing_html_by_url(url)
    page.set_content(html, wait_until="domcontentloaded")
    page.wait_for_timeout(wait_ms)
    return page.pdf(format=page_format)


def _render_urls(urls: list[str], page_format: str, wait_ms: int) -> bytes:
    """Launch Chromium once, render every URL, return PDF or ZIP bytes.

    Drives the Playwright **sync** API in the current process — so the caller
    must be in an event-loop-clean context. :func:`download_filing_pdf` runs
    this inside a dedicated subprocess (via ``_pdf_worker``) precisely so that
    contract always holds, even under Jupyter/Tornado on Windows.

    Single URL → PDF bytes. Multiple URLs → ZIP bytes (one PDF per filing).
    """
    sync_playwright = _ensure_playwright()
    single = len(urls) == 1

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = _make_context(browser)
        page = context.new_page()

        if single:
            result_bytes = _render_single(page, urls[0], page_format, wait_ms)
        else:
            buf = io.BytesIO()
            seen_names: dict[str, int] = {}
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
                for i, u in enumerate(urls):
                    pdf_bytes = _render_single(page, u, page_format, wait_ms)
                    name = _pdf_filename_from_url(u, i)
                    if name in seen_names:
                        seen_names[name] += 1
                        stem, ext = name.rsplit(".", 1)
                        name = f"{stem}_{seen_names[name]}.{ext}"
                    else:
                        seen_names[name] = 0
                    zf.writestr(name, pdf_bytes)
            result_bytes = buf.getvalue()

        browser.close()
        return result_bytes


def _render_urls_isolated(urls: list[str], page_format: str, wait_ms: int) -> bytes:
    """Render in a clean child process so the browser always starts.

    A headless-browser sync API needs a compatible asyncio state. Notebook
    kernels (Jupyter/IPython) and other async hosts leave the process's
    event-loop policy in a state where Playwright fails to launch — on Windows
    this surfaces as ``WinError 10014`` / "no running event loop". A fresh child
    process has none of that baggage: it sets the Proactor policy and runs the
    render exactly like a plain script.

    The child is this very file run with the hidden ``--_pdf-worker`` flag
    (see :func:`_pdf_worker_main`), so no separate worker module is needed.
    """
    tmpdir = tempfile.mkdtemp(prefix="sec_pdf_")
    spec_path = os.path.join(tmpdir, "spec.json")
    out_path = os.path.join(tmpdir, "out.bin")
    try:
        with open(spec_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "urls": urls,
                    "page_format": page_format,
                    "wait_ms": wait_ms,
                    "out_path": out_path,
                },
                f,
            )

        proc = subprocess.run(
            [sys.executable, os.path.abspath(__file__), _WORKER_FLAG, spec_path],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if proc.returncode == _WORKER_BLOCKED_CODE:
            raise SECAccessBlocked(proc.stderr.strip() or "SEC blocked the request.")
        if proc.returncode != 0:
            raise RuntimeError(
                "PDF rendering failed in the worker subprocess:\n"
                + (proc.stderr.strip() or "(no error output)")
            )

        with open(out_path, "rb") as f:
            return f.read()
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
# endregion



# ==============================================================================
# region : Common(for any types) SEC filings Downloader
# ==============================================================================
"""
downloads any types of SEC filings as pdf or as html files.

if you are using local machine, then type in the terminal as (4 for form4) :
python get_sec_filings_data.py AAPL 4 2023-01-01 2024-12-31

if you are using colab, then type in the cell as :
!python get_sec_filings_data.py AAPL 10-K 2023-01-01 2024-12-31 --out /content/filings

(전체 사용법은 파일 맨 위 "CLI 사용법" region 참고)

downloading filing from SEC requires a browser automation tool(e.g. chronium, selenium, playwrite, etc).
and we use headless version of it.

"""


def find_filings(
    ticker: str,
    form_type: str = "10-K,10-Q",
    date_from: str | None = None,
    date_to: str | None = None,
    count: int = 40,
    include_archive: bool | None = None,
) -> list[dict[str, Any]]:
    """Resolve a ticker + form + date window to filing rows — no parsing.

    This exists so callers never have to build a SEC document URL by hand.
    Each returned row already carries a ready-to-use ``document_url`` (the
    primary-document URL, resolved from EDGAR's submissions JSON), alongside
    ``form_type``, ``filing_date``, and ``accession_number``.

    Selection:
        - No date window          → the most recent ``count`` filings.
        - ``date_from``/``date_to`` → every filing whose *filing date* falls
          within the inclusive window (``count`` is ignored).

    Args:
        ticker:          Stock symbol (e.g. ``"AAPL"``).
        form_type:       Comma-separated form types (default ``"10-K,10-Q"``).
        date_from:       Inclusive lower bound, ``"YYYY-MM-DD"`` (optional).
        date_to:         Inclusive upper bound, ``"YYYY-MM-DD"`` (optional).
        count:           Max rows when no date window is given (default 40).
        include_archive: Walk older archive shards. Defaults to ``True`` when a
                         date window is given (older filings live in archive
                         shards, not the "recent" block), else ``False``.

    Returns:
        List of filing rows sorted by filing_date descending.

    Raises:
        ValueError: If the ticker cannot be resolved to a CIK.
    """
    cik, _ = lookup_cik(ticker)
    if not cik:
        raise ValueError(f"Unknown ticker: {ticker}")

    forms = {f.strip() for f in form_type.split(",") if f.strip()}

    windowed = bool(date_from or date_to)
    if include_archive is None:
        include_archive = windowed
    # When windowing, pull a wide slice so the window isn't truncated by
    # `count` before we filter — the date filter decides the result size.
    fetch_count = 10_000 if windowed else count

    rows = fetch_and_resolve(
        cik, count=fetch_count, include_archive=include_archive, forms=forms,
    )

    if date_from:
        rows = [r for r in rows if r["filing_date"] >= date_from]
    if date_to:
        rows = [r for r in rows if r["filing_date"] <= date_to]

    return rows


def download_filing_pdf_by_url(
    url: str | list[str],
    output_path: str | Path | None = None,
    page_format: str = "A4",
    wait_ms: int = 1500,
) -> bytes:
    """Render one or more SEC filings to PDF via headless Chromium using urls of the filings.

    This is the library equivalent of the server's
    ``GET /v1/api/download-pdf`` endpoint.

    - **Single URL** (``str``): returns raw PDF bytes.
    - **Multiple URLs** (``list[str]``): renders each URL to a separate
      PDF, bundles them into an in-memory ZIP archive, and returns the
      ZIP bytes.  Filenames inside the ZIP are derived from each URL's
      path (e.g. ``aapl-20240928.pdf``).

    The rendering runs in an isolated subprocess so it works from **any** host —
    including Jupyter/IPython notebooks on Windows, where Playwright's sync
    browser otherwise fails to start due to the event-loop policy. The browser
    is launched **once** in that subprocess and reused across all URLs.

    Args:
        url:          A single URL string, or a list of URL strings.
        output_path:  If given, write the result (PDF or ZIP) to this
                      file path. Parent directories are created
                      automatically.
        page_format:  PDF page format (default ``"A4"``).
                      Other values: ``"Letter"``, ``"Legal"``, etc.
        wait_ms:      Milliseconds to wait after each page load before
                      generating the PDF (default ``1500``).

    Returns:
        Raw PDF bytes (single URL) or ZIP bytes (multiple URLs).
        Also written to *output_path* if provided.

    Raises:
        RuntimeError:      If Playwright is not installed.
        ValueError:        If *url* is an empty list.
        SECAccessBlocked:  If SEC rate-limits the fetch.
    """
    urls = [url] if isinstance(url, str) else list(url)
    if not urls:
        raise ValueError("At least one URL is required.")

    result_bytes = _render_urls_isolated(urls, page_format, wait_ms)

    if output_path is not None:
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(result_bytes)

    return result_bytes


def download_filing_pdf_by_ticker(
    ticker: str,
    form_type: str = "10-K",
    date_from: str | None = None,
    date_to: str | None = None,
    output_path: str | Path | None = None,
    page_format: str = "A4",
    wait_ms: int = 1500,
    include_archive: bool | None = None,
) -> bytes:
    """Download SEC filing PDF(s) by ticker + form + date window.

    The URL-free counterpart to :func:`download_filing_pdf_by_url`: instead of a raw
    SEC URL (which you'd have to build from a CIK + accession + primary-document
    filename), you give what you actually know — the ticker, the form type, and
    an optional date range — and this resolves the matching filings' primary
    documents (via :func:`findata.find_filings`) and renders them.

    Selection:
        - No date window          → the single most recent filing → PDF bytes.
        - ``date_from``/``date_to`` → every filing in the window. One match
          returns PDF bytes; multiple matches return ZIP bytes (one PDF each).

    Args:
        ticker:          Stock symbol (e.g. ``"AAPL"``).
        form_type:       Form type to resolve (default ``"10-K"``). Comma-
                         separated values are allowed (e.g. ``"10-K,10-Q"``).
        date_from:       Inclusive lower bound, ``"YYYY-MM-DD"`` (optional).
        date_to:         Inclusive upper bound, ``"YYYY-MM-DD"`` (optional).
        output_path:     If given, also write the PDF/ZIP to this path.
        page_format:     PDF page format (default ``"A4"``).
        wait_ms:         Milliseconds to wait after each page load.
        include_archive: Walk older archive shards. Defaults to ``True`` when a
                         date window is given, else ``False``.

    Returns:
        Raw PDF bytes (one match) or ZIP bytes (multiple matches).

    Raises:
        RuntimeError: If Playwright is not installed.
        ValueError:   If the ticker is unknown, or no filing matches.
    """

    # No date window → just the latest filing. Windowed → everything in range
    # (find_filings ignores `count` when a window is given).
    rows = find_filings(
        ticker,
        form_type=form_type,
        date_from=date_from,
        date_to=date_to,
        count=1,
        include_archive=include_archive,
    )
    urls = [r["document_url"] for r in rows if r.get("document_url")]
    if not urls:
        raise ValueError(
            f"No {form_type} filing found for {ticker!r} "
            f"(date_from={date_from}, date_to={date_to})."
        )

    return download_filing_pdf_by_url(
        urls,
        output_path=output_path,
        page_format=page_format,
        wait_ms=wait_ms,
    )


"""
if you want to download raw html of the single filing, then use "_fetch_filing_html_by_url" function 
from "Common Utilities and Helper Functions/Classes" region.
"""

# endregion






# ==============================================================================
# region : Parsers by SEC filing type
# ==============================================================================
"""
parser function for each types of SEC filings. each functions parse 
"""


# 10k/10q footnotes parser

# 10k/10q business description parser

# 10k/10q management discussion and analysis parser

# 10k/10q risk factors parser

# 10k/10q legal proceedings parser

# 10k/10q financial statements parser

# 10k/10q cash flows parser

# 10k/10q balance sheets parser

# 10k/10q income statements parser

# endregion



# ==============================================================================
# region : Unified Facade for parsed SEC filings
# ==============================================================================
"""
예시 : 

PARSER_REGISTRY = {
    "10-K": parse_10k_10q,
    "10-Q": parse_10k_10q,
    "4": parse_form4,
    "8-K": parse_8k,
    "144": parse_form144,
}
def download_and_parse_filing(ticker: str, form_type: str, **kwargs):
    # 사용자가 가장 편하게 한 줄로 호출하는 메인 진입 함수
    # 1. 파일 다운로드 (또는 캐시된 파일 경로 획득)
    file_path = download_filing(ticker=ticker, form_type=form_type, **kwargs)
    
    # 2. 적절한 전용 파서 매핑 및 실행
    parser_func = PARSER_REGISTRY.get(form_type.upper())
    if not parser_func:
        raise ValueError(f"지원하지 않는 공시 유형입니다: {form_type}")
        
    return parser_func(file_path)
"""

def get_filing_text(
    ticker: str,
    form: str,
    document_url: str,
    accession_number: str = "",
    filing_date: str | None = None,
) -> dict[str, Any] | None:
    """Parse a specific filing's text sections (8-K, S-4, SC 13D, 144).

    Downloads the document and parses it using the appropriate parser.
    Returns the parsed result in memory. Nothing is saved to disk.

    Args:
        ticker:           Stock symbol.
        form:             Form type (``"8-K"``, ``"S-4"``, ``"SC 13D"``, ``"144"``).
        document_url:     URL of the primary document.
        accession_number: SEC accession number (optional).
        filing_date:      Filing date (optional).

    Returns:
        Parsed filing dict, or None on failure.
    """

    cik, _ = lookup_cik(ticker)

    # Import form-specific parsers
    from findata.sec.utils.sec_filings import parser_8k, parser_s4, parser_sc13, parser_144

    try:
        resp = requests.get(document_url, headers=HEADERS, timeout=60)
        resp.raise_for_status()
        content = resp.text
    except Exception as e:
        print(f"  [WARN] Download failed for {document_url}: {e}")
        return None

    parsers = {
        "8-K": parser_8k.parse_8k,
        "S-4": parser_s4.parse_s4,
        "SC 13D": parser_sc13.parse_sc13,
        "SC 13G": parser_sc13.parse_sc13,
        "144": parser_144.parse_144,
    }

    parse_fn = parsers.get(form)
    if not parse_fn:
        raise ValueError(f"No parser for form type: {form}")

    parsed = parse_fn(content)
    parsed.update({
        "cik": cik,
        "accession_number": accession_number,
        "form_type": form,
        "filing_date": filing_date,
        "document_url": document_url,
    })
    return parsed

# endregion



# ==============================================================================
# region : Getting SEC financial data(from 10k/10q) via EDGAR API
# ==============================================================================
"""
using SEC EDGAR API to get financial data(no footnotes are received via EDGAR API)
"""

def get_company_facts(ticker: str) -> dict | None:
    """Return raw companyfacts JSON for `ticker`, or None if unknown / missing."""
    cik, _ = lookup_cik(ticker)
    if not cik:
        return None

    facts_url = f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
    response = requests.get(facts_url, headers=HEADERS, timeout=60)
    if response.status_code != 200:
        return None
    return response.json()


def get_financials(ticker: str) -> list[dict[str, Any]]:
    """Fetch XBRL financial facts from SEC's companyfacts API.

    Returns a flat ``list[dict]`` where each dict represents one XBRL
    observation (concept, value, period, filing, etc.).
    Nothing is written to disk.

    Args:
        ticker: Stock symbol (e.g. ``"AAPL"``).

    Returns:
        List of fact dicts with keys: taxonomy, concept, label, unit,
        period_start, period_end, val, accn, fy, fp, form, filed, frame.

    Raises:
        ValueError: If the ticker cannot be resolved to a CIK or
                    no facts are available.

    Example::

        >>> fact_data = get_financials("AAPL")
        >>> fact_data[0]  # first fact dict
    """
    cik, _ = lookup_cik(ticker)
    if not cik:
        raise ValueError(f"Unknown ticker: {ticker}")

    facts_json = get_company_facts(ticker)
    if not facts_json:
        raise ValueError(f"No financial facts found for {ticker}")

    rows: list[dict[str, Any]] = []
    cik_padded = str(facts_json.get("cik", cik)).zfill(10)

    for taxonomy, concepts in facts_json.get("facts", {}).items():
        for concept, payload in concepts.items():
            label = payload.get("label")
            for unit, observations in payload.get("units", {}).items():
                for obs in observations:
                    if "end" not in obs or "val" not in obs:
                        continue
                    rows.append({
                        "cik": cik_padded,
                        "taxonomy": taxonomy,
                        "concept": concept,
                        "label": label,
                        "unit": unit,
                        "period_start": obs.get("start"),
                        "period_end": obs["end"],
                        "val": obs["val"],
                        "accn": obs.get("accn"),
                        "fy": obs.get("fy"),
                        "fp": obs.get("fp"),
                        "form": obs.get("form"),
                        "filed": obs.get("filed"),
                        "frame": obs.get("frame"),
                    })

    return rows

# endregion




# ==============================================================================
# region : PDF render worker (subprocess entry point)
# ==============================================================================
"""
_render_urls_isolated() 가 이 파일을 아래처럼 자식 프로세스로 다시 실행한다:

    python get_sec_filings_data.py --_pdf-worker <spec.json>

사람이 직접 칠 명령어는 아니다. (finData의 findata/sec/_pdf_worker.py 를 대체)

Protocol:
    - spec.json: ``{urls, page_format, wait_ms, out_path}``.
    - On success: writes the PDF/ZIP bytes to ``out_path`` and exits 0.
    - On SEC rate-limit block: writes the message to stderr and exits with
      ``_WORKER_BLOCKED_CODE`` so the parent re-raises ``SECAccessBlocked``.
    - On any other error: exits non-zero with the traceback on stderr.
"""


def _pdf_worker_main(spec_path: str) -> int:
    with open(spec_path, encoding="utf-8") as f:
        spec = json.load(f)

    # Windows: Playwright requires the Proactor event loop. Set it before the
    # render path touches asyncio (the parent may have run under a Selector
    # policy installed by Jupyter/Tornado).
    if sys.platform.startswith("win"):
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

    try:
        data = _render_urls(spec["urls"], spec["page_format"], spec["wait_ms"])
    except SECAccessBlocked as e:
        sys.stderr.write(str(e))
        return _WORKER_BLOCKED_CODE

    with open(spec["out_path"], "wb") as f:
        f.write(data)
    return 0

# endregion



# ==============================================================================
# region : CLI (command line) - SEC filings -> PDF / ZIP
# ==============================================================================
"""
명령어 사용법은 파일 맨 위 "CLI 사용법" region 참고.

    python get_sec_filings_data.py TSLA AAPL 10-Q 2020-01-01 2026-06-30
"""

ZIP_MAGIC = b"PK\x03\x04"

# A ticker is pure letters (optionally with '.'/'-', e.g. BRK.B) and no digits.
# Every SEC form token carries a digit (10-K, 10-Q, 8-K, 4, S-1), and dates are
# YYYY-MM-DD, so "leading letter-only tokens = tickers" splits the args cleanly.
_TICKER_RE = re.compile(r"^[A-Za-z][A-Za-z.\-]*$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


###-------------- Shared ZIP helpers --------------###
def _writestr_unique(zf: zipfile.ZipFile, name: str, data: bytes,
                     seen: dict[str, int]) -> None:
    """Write *data* into *zf* under *name*, disambiguating collisions."""
    if name in seen:
        seen[name] += 1
        stem, dot, ext = name.rpartition(".")
        name = f"{stem}_{seen[name]}.{ext}" if dot else f"{name}_{seen[name]}"
    else:
        seen[name] = 0
    zf.writestr(name, data)


def _add_to_zip(zf: zipfile.ZipFile, ticker: str, data: bytes,
                fallback_name: str, seen: dict[str, int]) -> None:
    """Add one ticker's download result into *zf*, prefixed with the ticker.

    ``data`` is either raw PDF bytes (a single match) or ZIP bytes (many
    matches). A ZIP is flattened — each member is re-added as ``TICKER_member``;
    single bytes become ``TICKER_<fallback_name>``.
    """
    if data[:4] == ZIP_MAGIC:
        src = zipfile.ZipFile(io.BytesIO(data))
        for info in src.infolist():
            if info.is_dir():
                continue
            member = info.filename.rsplit("/", 1)[-1]
            _writestr_unique(zf, f"{ticker}_{member}", src.read(info), seen)
    else:
        _writestr_unique(zf, f"{ticker}_{fallback_name}", data, seen)


def _download_multi(tickers, fetch_fn, fallback_name, out_dir: Path,
                    out_stem: str, noun: str) -> int:
    """Fetch each ticker, merge results into one ticker-prefixed ZIP, report.

    ``fetch_fn(ticker)`` returns PDF/ZIP bytes. Per-ticker failures are caught
    so one bad ticker never sinks the rest (continue-and-report).
    """
    buf = io.BytesIO()
    seen: dict[str, int] = {}
    succeeded: list[str] = []
    failed: list[tuple[str, str]] = []

    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for t in tickers:
            print(f"  - {t} ...", end=" ", flush=True)
            try:
                data = fetch_fn(t)
            except SECAccessBlocked as e:
                print("SEC RATE-LIMITED")
                failed.append((t, f"SEC rate-limited: {e}"))
                continue
            except (ValueError, RuntimeError) as e:
                print("skipped")
                failed.append((t, str(e)))
                continue
            except Exception as e:  # noqa: BLE001 - keep going, record the reason
                print("error")
                failed.append((t, f"{type(e).__name__}: {e}"))
                continue

            before = len(zf.namelist())
            _add_to_zip(zf, t, data, fallback_name, seen)
            added = len(zf.namelist()) - before
            print(f"ok ({added} file{'' if added == 1 else 's'})")
            succeeded.append(t)

    if not succeeded:
        print(f"\n[FAILED] No {noun} downloaded for any ticker:")
        for t, why in failed:
            print(f"  - {t}: {why}")
        return 1

    out_path = out_dir / f"{out_stem}.zip"
    payload = buf.getvalue()
    out_path.write_bytes(payload)

    names = zipfile.ZipFile(io.BytesIO(payload)).namelist()
    print(f"\nSaved: {out_path}")
    print(f"  size : {len(payload):,} bytes")
    print(f"  type : ZIP with {len(names)} {noun} from {len(succeeded)} ticker(s)")
    for n in names:
        print(f"           - {n}")
    if failed:
        print(f"\n  {len(failed)} ticker(s) failed:")
        for t, why in failed:
            print(f"           - {t}: {why}")
    print("\nSUCCESS - unzip the file above.")
    return 0


def _ticker_stem(tickers: list[str]) -> str:
    """Short filename stem for a group of tickers."""
    return "_".join(tickers) if len(tickers) <= 4 else f"{len(tickers)}tickers"


def _pop_out_dir(args: list[str]) -> tuple[list[str], Path]:
    """Strip ``--out DIR`` (or ``--out=DIR``) from *args*; default ./output."""
    rest: list[str] = []
    out_dir = OUT_DIR
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--out" and i + 1 < len(args):
            out_dir = Path(args[i + 1])
            i += 2
            continue
        if a.startswith("--out="):
            out_dir = Path(a.split("=", 1)[1])
        else:
            rest.append(a)
        i += 1
    return rest, out_dir


###-------------- Filings --------------###
def _split_filing_args(args: list[str]):
    """Parse ``[TICKER...] [FORM] [DATE_FROM] [DATE_TO]``.

    Returns ``(tickers, form, date_from, date_to)``.
    """
    tickers: list[str] = []
    idx = 0
    while idx < len(args) and _TICKER_RE.match(args[idx]):
        tickers.append(args[idx].upper())
        idx += 1

    form = None
    dates: list[str] = []
    for tok in args[idx:]:
        if _DATE_RE.match(tok):
            dates.append(tok)
        else:
            form = tok.upper()  # last non-date token wins as the form

    if not tickers:
        tickers = ["AAPL"]
    form = form or "10-K"
    date_from = dates[0] if dates else None
    date_to = dates[1] if len(dates) > 1 else None
    return tickers, form, date_from, date_to


def _form_slug(form: str) -> str:
    """Filename-safe form label: '10-K' -> '10K', '10-K,10-Q' -> '10K+10Q'."""
    return form.replace("-", "").replace(",", "+").replace(" ", "")


def _run_filing_single(ticker, form, date_from, date_to, out_dir: Path) -> int:
    """Download SEC filing(s) as PDF for a single ticker."""
    if date_from or date_to:
        print(f"Downloading all {form} for {ticker} in [{date_from} .. {date_to}] ...")
    else:
        print(f"Downloading latest {form} for {ticker} ...")

    try:
        # No output_path here: we inspect the bytes first to pick .pdf vs .zip,
        # then write with the correct extension.
        data = download_filing_pdf_by_ticker(
            ticker,
            form_type=form,
            date_from=date_from,
            date_to=date_to,
        )
    except SECAccessBlocked as e:
        print("\n[SEC RATE-LIMITED] SEC blocked the request:")
        print(f"  {e}")
        print("  Wait a few minutes and try again; set FINDATA_SEC_USER_AGENT.")
        return 1
    except ValueError as e:
        print(f"\n[BAD INPUT] {e}")
        return 1
    except RuntimeError as e:
        print(f"\n[ERROR] {e}")
        return 1

    is_zip = data[:4] == ZIP_MAGIC
    is_pdf = data[:5] == b"%PDF-"

    suffix = f"_{date_from}_{date_to}" if (date_from or date_to) else ""
    ext = "zip" if is_zip else "pdf"
    out_path = out_dir / f"{ticker}_{_form_slug(form)}{suffix}.{ext}"
    out_path.write_bytes(data)

    print(f"\nSaved: {out_path}")
    print(f"  size : {len(data):,} bytes")
    if is_zip:
        names = zipfile.ZipFile(io.BytesIO(data)).namelist()
        print(f"  type : ZIP with {len(names)} filing(s)")
        for n in names:
            print(f"           - {n}")
        print("\nSUCCESS - unzip the file above.")
        return 0
    if is_pdf:
        print("  type : single PDF")
        print("\nSUCCESS - open the file above.")
        return 0

    print("\nSomething is off - not a clean PDF/ZIP. Tell Claude this output.")
    return 1


def _run_filing(args: list[str]) -> int:
    """Download SEC filing(s) as PDF for one or more tickers."""
    args, out_dir = _pop_out_dir(args)
    out_dir.mkdir(parents=True, exist_ok=True)
    tickers, form, date_from, date_to = _split_filing_args(args)

    if len(tickers) == 1:
        return _run_filing_single(tickers[0], form, date_from, date_to, out_dir)

    if date_from or date_to:
        print(f"Downloading all {form} for {', '.join(tickers)} "
              f"in [{date_from} .. {date_to}] ...")
    else:
        print(f"Downloading latest {form} for {', '.join(tickers)} ...")

    suffix = f"_{date_from}_{date_to}" if (date_from or date_to) else ""
    fallback = f"{_form_slug(form)}{suffix}.pdf"
    out_stem = f"{_ticker_stem(tickers)}_{_form_slug(form)}{suffix}"

    def fetch(ticker: str) -> bytes:
        return download_filing_pdf_by_ticker(
            ticker, form_type=form, date_from=date_from, date_to=date_to,
        )

    return _download_multi(tickers, fetch, fallback, out_dir, out_stem, "filing(s)")


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv

    # Internal: PDF render subprocess (see "PDF render worker" region).
    if argv and argv[0] == _WORKER_FLAG:
        return _pdf_worker_main(argv[1])

    if argv and argv[0].lower() in ("-h", "--help", "help"):
        print(__doc__ or "See the 'CLI 사용법' region at the top of this file.")
        return 0

    # finData의 download.py 호환: 맨 앞의 "filing" 토큰은 있어도/없어도 됨.
    if argv and argv[0].lower() == "filing":
        argv = argv[1:]

    return _run_filing(argv)


if __name__ == "__main__":
    raise SystemExit(main())

# endregion
