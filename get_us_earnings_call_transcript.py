# ==============================================================================
# region : CLI 사용법 (cmd / PowerShell / terminal)
# ==============================================================================
"""
미국 기업 어닝콜(earnings call) 녹취록을 TXT로 다운로드하는 CLI.
Tavily 웹 검색(investing.com 우선 -> fool.com, rev.com, seekingalpha.com,
insidermonkey.com 순으로 대체)으로 찾아서 본문을 추출한다.
결과물은 ./output/ 폴더에 저장된다 (--out 으로 변경 가능).

[사전 준비 - 최초 1회]
    pip install -r requirements.txt          (tavily-python, python-dotenv)
    .env 에 TAVILY_API_KEY=... 설정

[명령어 형식]
    python get_us_earnings_call_transcript.py TICKER [TICKER ...] 시작연도 시작분기 [끝연도 끝분기] [--out 폴더]

    - TICKER : 맨 앞에 1개 이상 (예: AAPL MSFT)
    - 연도/분기 : 회계연도(fiscal year)와 분기(1~4). 양끝 포함.
               끝연도/끝분기를 생략하면 → 그 분기 1개만 (.txt)
               범위를 주면 → 분기마다 1개씩 (2개 이상이면 ZIP)
    - 못 찾은 분기는 건너뛰고(skip) 찾은 것만 저장한다.
    - 티커가 2개 이상이면 → ZIP 1개로 합치고 각 파일명 앞에 "TICKER_" 를 붙인다.

[예시]
    python get_us_earnings_call_transcript.py AAPL 2024 4                  # 한 분기 -> .txt 1개
    python get_us_earnings_call_transcript.py AAPL 2020 1 2026 2           # 분기 범위 -> ZIP
    python get_us_earnings_call_transcript.py AAPL MSFT 2020 1 2026 2      # 두 회사 -> ZIP 1개
    python get_us_earnings_call_transcript.py NVDA 2025 1 2025 4 --out D:\\calls

[주의]
    - 분기 1개당 Tavily 검색/추출 크레딧을 쓴다 (캐시 없음). 범위를 크게 잡으면 크레딧 소모가 크다.
    - 회사마다 회계연도가 다르다 (예: AAPL FY2024 Q4 = 2024년 7~9월).
"""
# endregion



# ==============================================================================
# region : Environments and Configs
# ==============================================================================
# (주석으로 둔 이유: 위 docstring 외의 문자열 블록이 `from __future__` 앞에 오면 SyntaxError)

from __future__ import annotations

import io
import os
import re
import sys
import zipfile
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

# Load .env sitting next to this script (TAVILY_API_KEY, ...)
try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent / ".env")
except ImportError:
    pass

TAVILY_API_KEY = os.environ.get("TAVILY_API_KEY")

# Where the CLI writes its TXTs/ZIPs (override with --out).
OUT_DIR = Path(__file__).resolve().parent / "output"


# The transcript source to try first. Only if investing.com yields no usable
# transcript do we search the fallback sources below.
PRIMARY_DOMAIN = "investing.com"

# Searched (as a second Tavily pass) only when the primary domain comes up empty.
FALLBACK_DOMAINS = [
    "fool.com",
    "rev.com",
    "seekingalpha.com",
    "insidermonkey.com",
]

# Full set of domains we may ever search (primary first).
TRANSCRIPT_DOMAINS = [PRIMARY_DOMAIN, *FALLBACK_DOMAINS]

# Relative preference used to rank results *within* the fallback pass.
DOMAIN_PRIORITY = {
    "fool.com": 100,
    "rev.com": 80,
    "insidermonkey.com": 60,
    "seekingalpha.com": 40,
}

# Pages shorter than this are teasers/paywalls, not full transcripts.
MIN_TRANSCRIPT_CHARS = 2000

# endregion



# ==============================================================================
# region : Getting Earnings-Call Transcript from web
# ==============================================================================
"""
this require you a TAVILY_API key.
HOWEVER, you can use whatever web search API services. just replace the Tavily
client calls (client.search / client.extract) in _search_and_extract().
"""


def _domain_of(url: str) -> str:
    netloc = urlparse(url).netloc.lower()
    return netloc[4:] if netloc.startswith("www.") else netloc


def _score_result(result: dict, ticker: str, fiscal_year: int, fiscal_quarter: int) -> int:
    title = (result.get("title") or "").lower()
    url = result.get("url") or ""
    domain = _domain_of(url)

    score = DOMAIN_PRIORITY.get(domain, 0)
    if ticker.lower() in title:
        score += 30
    if str(fiscal_year) in title:
        score += 20
    if re.search(rf"\bq{fiscal_quarter}\b", title):
        score += 20
    if "transcript" in title:
        score += 10
    return score


def _search_and_extract(
    client,
    query: str,
    domains: list[str],
    ticker: str,
    year: int,
    quarter: int,
) -> dict[str, Any] | None:
    """Run one Tavily search restricted to *domains*, then extract the best
    usable transcript from the ranked results.

    Returns a transcript dict, or ``None`` if the search returned nothing or no
    candidate produced a long-enough transcript.
    """
    search_resp = client.search(
        query=query,
        include_domains=domains,
        max_results=8,
        search_depth="advanced",
    )
    results = search_resp.get("results") or []
    if not results:
        return None

    ranked = sorted(
        results,
        key=lambda r: _score_result(r, ticker, year, quarter),
        reverse=True,
    )

    for candidate in ranked:
        url = candidate.get("url")
        if not url:
            continue
        try:
            extract_resp = client.extract(urls=[url], extract_depth="advanced")
        except Exception as e:
            print(f"  [extract failed] {url}: {e}")
            continue

        items = extract_resp.get("results") or []
        if not items:
            continue
        text = (items[0].get("raw_content") or "").strip()
        if len(text) < MIN_TRANSCRIPT_CHARS:
            print(f"  [too short, skipping] {url} ({len(text)} chars)")
            continue

        return {
            "ticker": ticker,
            "fiscal_year": year,
            "fiscal_quarter": quarter,
            "source_url": url,
            "source_domain": _domain_of(url),
            "title": candidate.get("title"),
            "transcript_text": text,
        }

    return None


def get_transcript(
    ticker: str,
    year: int,
    quarter: int,
) -> dict[str, Any] | None:
    """Fetch an earnings call transcript via Tavily.

    Searches for the transcript across multiple sources, extracts the
    best match, and returns it in memory. Nothing is cached to disk —
    each call uses Tavily API credits.

    Args:
        ticker:  Stock symbol (e.g. ``"AAPL"``).
        year:    Fiscal year (e.g. ``2024``).
        quarter: Fiscal quarter (``1``–``4``).

    Returns:
        Dict with keys: ticker, fiscal_year, fiscal_quarter, source_url,
        source_domain, title, transcript_text.
        Returns ``None`` if no suitable transcript was found.

    Raises:
        ValueError:    If quarter is not 1-4.
        RuntimeError:  If TAVILY_API_KEY is not set.
    """
    if not (1 <= quarter <= 4):
        raise ValueError("quarter must be 1-4")

    ticker = ticker.upper()

    api_key = os.environ.get("TAVILY_API_KEY") or TAVILY_API_KEY
    if not api_key:
        raise RuntimeError("TAVILY_API_KEY environment variable is not set")

    try:
        from tavily import TavilyClient
    except ImportError:
        raise RuntimeError("tavily-python is not installed: pip install tavily-python")
    client = TavilyClient(api_key=api_key)

    query = f"{ticker} Q{quarter} {year} earnings call transcript"

    # Phase 1 — try investing.com first.
    transcript = _search_and_extract(
        client, query, [PRIMARY_DOMAIN], ticker, year, quarter
    )
    if transcript is not None:
        return transcript

    # Phase 2 — investing.com had nothing usable; fall back to the other sources.
    print(f"  [{PRIMARY_DOMAIN} miss] falling back to "
          f"{', '.join(FALLBACK_DOMAINS)}")
    return _search_and_extract(
        client, query, FALLBACK_DOMAINS, ticker, year, quarter
    )


def _expand_quarters(
    year_from: int,
    quarter_from: int,
    year_to: int,
    quarter_to: int,
) -> list[tuple[int, int]]:
    """Enumerate every (year, quarter) from the start to the end quarter.

    Quarters are treated as a single running index (``year*4 + (quarter-1)``)
    so the range spans year boundaries. The bounds are inclusive, and swapped
    if given in reverse order.
    """
    start = year_from * 4 + (quarter_from - 1)
    end = year_to * 4 + (quarter_to - 1)
    if end < start:
        start, end = end, start
    return [(idx // 4, idx % 4 + 1) for idx in range(start, end + 1)]


def download_transcripts_by_ticker(
    ticker: str,
    year_from: int,
    quarter_from: int,
    year_to: int | None = None,
    quarter_to: int | None = None,
    output_path: str | Path | None = None,
) -> bytes:
    """Download earnings call transcript(s) as text by ticker + quarter range.

    The transcript analog of ``download_filing_pdf_by_ticker`` in
    get_sec_filings_data.py: you give a range of fiscal quarters, and each is
    resolved via :func:`get_transcript` (Tavily search + extract) and written
    out as plain text. Stateless — nothing is cached; each quarter spends
    Tavily credits.

    Selection:
        - Single quarter (no ``*_to``) → the transcript text as UTF-8 bytes.
        - Multiple quarters            → a ZIP archive (one ``.txt`` per call).

    Quarters with no findable transcript are skipped with a warning; the result
    contains only the ones that were found. Raises if none were found at all.

    Args:
        ticker:        Stock symbol (e.g. ``"AAPL"``).
        year_from:     Fiscal year of the first quarter (e.g. ``2020``).
        quarter_from:  Fiscal quarter of the first quarter (``1``-``4``).
        year_to:       Fiscal year of the last quarter. Defaults to ``year_from``.
        quarter_to:    Fiscal quarter of the last quarter. Defaults to
                       ``quarter_from`` (i.e. a single quarter).
        output_path:   If given, also write the result (txt or zip) to this path.

    Returns:
        UTF-8 text bytes (single quarter) or ZIP bytes (multiple quarters).

    Raises:
        ValueError:   If a quarter is outside 1-4, or no transcript was found.
        RuntimeError: If TAVILY_API_KEY is not set.
    """
    ticker = ticker.upper()
    if year_to is None:
        year_to = year_from
    if quarter_to is None:
        quarter_to = quarter_from
    for q in (quarter_from, quarter_to):
        if not (1 <= q <= 4):
            raise ValueError(f"quarter must be 1-4 (got {q})")

    quarters = _expand_quarters(year_from, quarter_from, year_to, quarter_to)

    found: list[tuple[str, str]] = []  # (filename, transcript_text)
    for year, quarter in quarters:
        transcript = get_transcript(ticker, year=year, quarter=quarter)
        if not transcript:
            print(f"  [not found] {ticker} Q{quarter} {year} - skipping")
            continue
        name = f"{ticker}_{year}_Q{quarter}.txt"
        text = transcript["transcript_text"]
        found.append((name, text))
        print(f"  [ok] {name} ({len(text):,} chars) <- {transcript['source_domain']}")

    if not found:
        raise ValueError(
            f"No transcripts found for {ticker} in the requested quarter range "
            f"({year_from} Q{quarter_from} .. {year_to} Q{quarter_to})."
        )

    if len(found) == 1:
        result_bytes = found[0][1].encode("utf-8")
    else:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for name, text in found:
                zf.writestr(name, text)
        result_bytes = buf.getvalue()

    if output_path is not None:
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(result_bytes)

    return result_bytes

# endregion



# ==============================================================================
# region : CLI (command line) - transcripts -> TXT / ZIP
# ==============================================================================
"""
명령어 사용법은 파일 맨 위 "CLI 사용법" region 참고.

    python get_us_earnings_call_transcript.py AAPL MSFT 2020 1 2026 2
"""

ZIP_MAGIC = b"PK\x03\x04"

# Tickers are the leading letter-only tokens; years/quarters are digits.
_TICKER_RE = re.compile(r"^[A-Za-z][A-Za-z.\-]*$")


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
    """Add one ticker's result into *zf*, prefixed with the ticker.

    ``data`` is either raw TXT bytes (one quarter) or ZIP bytes (many quarters).
    A ZIP is flattened — each member is re-added as ``TICKER_member``; single
    bytes become ``TICKER_<fallback_name>``.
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

    Per-ticker failures are caught so one bad ticker never sinks the rest.
    """
    buf = io.BytesIO()
    seen: dict[str, int] = {}
    succeeded: list[str] = []
    failed: list[tuple[str, str]] = []

    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for t in tickers:
            print(f"  - {t} ...", flush=True)
            try:
                data = fetch_fn(t)
            except (ValueError, RuntimeError) as e:
                print(f"  - {t}: skipped")
                failed.append((t, str(e)))
                continue
            except Exception as e:  # noqa: BLE001 - keep going, record the reason
                print(f"  - {t}: error")
                failed.append((t, f"{type(e).__name__}: {e}"))
                continue

            before = len(zf.namelist())
            _add_to_zip(zf, t, data, fallback_name, seen)
            added = len(zf.namelist()) - before
            print(f"  - {t}: ok ({added} file{'' if added == 1 else 's'})")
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


###-------------- Transcripts --------------###
def _split_transcript_args(args: list[str]):
    """Parse ``[TICKER...] YEAR_FROM Q_FROM [YEAR_TO Q_TO]``.

    Returns ``(tickers, nums)`` where nums are the trailing (non-ticker) tokens.
    """
    tickers: list[str] = []
    idx = 0
    while idx < len(args) and _TICKER_RE.match(args[idx]):
        tickers.append(args[idx].upper())
        idx += 1
    return tickers, args[idx:]


def _run_transcript_single(ticker, year_from, quarter_from, year_to,
                           quarter_to, out_dir: Path) -> int:
    """Download earnings call transcript(s) as TXT for a single ticker."""
    windowed = year_to is not None or quarter_to is not None
    if windowed:
        print(f"Downloading transcripts for {ticker} from "
              f"{year_from} Q{quarter_from} to {year_to} Q{quarter_to} ...")
    else:
        print(f"Downloading transcript for {ticker} {year_from} Q{quarter_from} ...")

    try:
        # No output_path here: inspect the bytes to pick .txt vs .zip.
        data = download_transcripts_by_ticker(
            ticker,
            year_from,
            quarter_from,
            year_to=year_to,
            quarter_to=quarter_to,
        )
    except ValueError as e:
        print(f"\n[BAD INPUT / NOT FOUND] {e}")
        return 1
    except RuntimeError as e:
        print(f"\n[CONFIG] {e}")
        print("  Set TAVILY_API_KEY (in your environment or the .env file).")
        return 1

    is_zip = data[:4] == ZIP_MAGIC

    if windowed:
        suffix = f"_{year_from}Q{quarter_from}_{year_to}Q{quarter_to}"
    else:
        suffix = f"_{year_from}Q{quarter_from}"
    ext = "zip" if is_zip else "txt"
    out_path = out_dir / f"{ticker}_transcript{suffix}.{ext}"
    out_path.write_bytes(data)

    print(f"\nSaved: {out_path}")
    print(f"  size : {len(data):,} bytes")
    if is_zip:
        names = zipfile.ZipFile(io.BytesIO(data)).namelist()
        print(f"  type : ZIP with {len(names)} transcript(s)")
        for n in names:
            print(f"           - {n}")
        print("\nSUCCESS - unzip the file above.")
    else:
        print("  type : single TXT")
        print("\nSUCCESS - open the file above.")
    return 0


def _usage() -> None:
    print("Usage: python get_us_earnings_call_transcript.py TICKER [TICKER...] "
          "YEAR_FROM Q_FROM [YEAR_TO Q_TO] [--out DIR]")
    print("  e.g. python get_us_earnings_call_transcript.py AAPL 2024 4")
    print("       python get_us_earnings_call_transcript.py AAPL MSFT 2020 1 2026 2")


def _run_transcript(args: list[str]) -> int:
    """Download earnings call transcript(s) as TXT for one or more tickers.

    args = [ticker..., year_from, quarter_from, (year_to), (quarter_to)]
    """
    args, out_dir = _pop_out_dir(args)
    tickers, nums = _split_transcript_args(args)

    if not tickers or len(nums) < 2:
        _usage()
        return 1

    try:
        year_from = int(nums[0])
        quarter_from = int(nums[1])
        year_to = int(nums[2]) if len(nums) > 2 else None
        quarter_to = int(nums[3]) if len(nums) > 3 else None
    except ValueError:
        print("\n[BAD INPUT] year and quarter must be integers.")
        return 1

    out_dir.mkdir(parents=True, exist_ok=True)

    if len(tickers) == 1:
        return _run_transcript_single(
            tickers[0], year_from, quarter_from, year_to, quarter_to, out_dir
        )

    windowed = year_to is not None or quarter_to is not None
    if windowed:
        print(f"Downloading transcripts for {', '.join(tickers)} from "
              f"{year_from} Q{quarter_from} to {year_to} Q{quarter_to} ...")
        suffix = f"_{year_from}Q{quarter_from}_{year_to}Q{quarter_to}"
    else:
        print(f"Downloading transcripts for {', '.join(tickers)} "
              f"{year_from} Q{quarter_from} ...")
        suffix = f"_{year_from}Q{quarter_from}"

    fallback = f"transcript{suffix}.txt"
    out_stem = f"{_ticker_stem(tickers)}_transcript{suffix}"

    def fetch(ticker: str) -> bytes:
        return download_transcripts_by_ticker(
            ticker, year_from, quarter_from,
            year_to=year_to, quarter_to=quarter_to,
        )

    return _download_multi(tickers, fetch, fallback, out_dir, out_stem, "transcript(s)")


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv

    if not argv or argv[0].lower() in ("-h", "--help", "help"):
        print(__doc__ or "")
        _usage()
        return 0 if argv else 1

    # finData의 download.py 호환: 맨 앞의 "transcript" 토큰은 있어도/없어도 됨.
    if argv[0].lower() == "transcript":
        argv = argv[1:]

    return _run_transcript(argv)


if __name__ == "__main__":
    raise SystemExit(main())

# endregion
