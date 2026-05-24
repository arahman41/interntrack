"""
scraper_dice.py — Dice.com tech job discovery.

Strategy (API-first with Playwright fallback):
  1. Try the Dice public search API — fast, structured JSON.
  2. If the API returns 403 or fails, fall back to Playwright
     headless scraping of dice.com/jobs.

API endpoint:
  GET https://job-search-api.svc.dhigroupinc.com/v1/dice/jobs/search
  Params: q, countryCode2=US, pageSize=20, pageNumber=1, language=en
  Headers: User-Agent: Mozilla/5.0

Response shape:
  response["data"]["data"] — list of job objects

Filters applied before saving:
  • Posted within the last 30 days (postedDate field)
  • Title contains at least one relevance keyword (see _TITLE_KEYWORDS)

Run:
    python scraper_dice.py
    python scraper_dice.py "SDET intern"
"""

from __future__ import annotations

import hashlib
import re
import sys
from datetime import datetime, timedelta, timezone
from typing import Optional

import requests
from dotenv import load_dotenv

load_dotenv()

from database.db import get_db_context, engine   # noqa: E402
from database.models import Job, Platform         # noqa: E402
from sqlalchemy import text                       # noqa: E402


# ── Config ─────────────────────────────────────────────────────────────────────

API_URL       = "https://job-search-api.svc.dhigroupinc.com/v1/dice/jobs/search"
FALLBACK_URL  = "https://www.dice.com/jobs"
PAGE_SIZE     = 20
MAX_PAGES     = 5        # caps at 100 jobs per keyword via API
MAX_SCROLLS   = 8        # Playwright fallback scroll passes
MAX_CARDS     = 100      # Playwright fallback hard cap
RECENCY_DAYS  = 30       # ignore jobs older than this

# Title must contain at least one of these (case-insensitive) to be saved
_TITLE_KEYWORDS = (
    "intern", "sdet", "qa", "quality", "automation", "test",
    "engineer", "developer", "software", "python", "data",
)

_DEFAULT_KEYWORD = "software engineer intern"


# ── Schema guard ───────────────────────────────────────────────────────────────

def _ensure_dice_enum() -> None:
    """Add 'dice' to the PostgreSQL platform enum if missing. Idempotent."""
    try:
        with engine.connect().execution_options(
            isolation_level="AUTOCOMMIT"
        ) as conn:
            conn.execute(
                text("ALTER TYPE platform ADD VALUE IF NOT EXISTS 'dice'")
            )
    except Exception:
        pass   # value already present or non-PostgreSQL environment


# ── Recency + relevance filters ────────────────────────────────────────────────

def _is_recent(posted_date: str) -> bool:
    """
    Return True if the postedDate string represents a job posted within
    RECENCY_DAYS.  Handles ISO-8601 timestamps and epoch-millisecond integers.
    Unknown formats are treated as recent (fail-open).
    """
    if not posted_date:
        return True
    cutoff = datetime.now() - timedelta(days=RECENCY_DAYS)
    try:
        # ISO-8601: "2025-03-10T14:22:00.000Z"
        dt = datetime.fromisoformat(posted_date.replace("Z", "+00:00"))
        # Make both offset-naive for comparison
        dt = dt.replace(tzinfo=None)
        return dt >= cutoff
    except Exception:
        pass
    try:
        # Epoch milliseconds (integer or string)
        ms = int(posted_date)
        dt = datetime.utcfromtimestamp(ms / 1000)
        return dt >= cutoff
    except Exception:
        pass
    return True   # unknown format — keep the job


def _is_relevant(title: str) -> bool:
    """Return True if title contains at least one keyword from _TITLE_KEYWORDS."""
    tl = title.lower()
    return any(kw in tl for kw in _TITLE_KEYWORDS)


# ── External ID ────────────────────────────────────────────────────────────────

def _make_external_id(job_id: str, url: str, company: str, title: str) -> str:
    """
    Prefer the Dice job ID from the API response or URL slug.
    Falls back to a short MD5 of company+title.
    """
    if job_id:
        return f"dice_{job_id}"
    # Extract numeric or UUID-like segment from URL path
    m = re.search(r"/([a-f0-9\-]{8,})", url)
    if m:
        return f"dice_{m.group(1)}"
    key = f"dice::{company.lower().strip()}::{title.lower().strip()}"
    return "dice_" + hashlib.md5(key.encode()).hexdigest()[:20]


# ── API path ───────────────────────────────────────────────────────────────────

def _api_headers() -> dict:
    return {"User-Agent": "Mozilla/5.0", "x-api-key": ""}


def _fetch_page(keyword: str, page: int) -> Optional[list[dict]]:
    """
    Fetch one page from the Dice search API.
    Returns a list of raw job dicts, or None on fatal error (caller should
    switch to Playwright fallback).
    """
    params = {
        "q":            keyword,
        "countryCode2": "US",
        "pageSize":     PAGE_SIZE,
        "pageNumber":   page,
        "language":     "en",
    }
    try:
        resp = requests.get(
            API_URL,
            params=params,
            headers=_api_headers(),
            timeout=20,
        )
        if resp.status_code == 403:
            print("   ⚠️  Dice API returned 403 — switching to Playwright fallback")
            return None
        resp.raise_for_status()
        body = resp.json()
        # Navigate: body["data"]["data"]
        inner = (body.get("data") or {}).get("data")
        if not isinstance(inner, list):
            print(f"   ⚠️  Unexpected Dice API shape on page {page}")
            return []
        return inner
    except requests.HTTPError as e:
        if e.response is not None and e.response.status_code == 403:
            return None   # trigger fallback
        print(f"   ⚠️  Dice API HTTP error (page {page}): {e}")
        return []
    except Exception as e:
        print(f"   ⚠️  Dice API error (page {page}): {e}")
        return []


def _parse_api_job(raw: dict) -> Optional[dict]:
    """
    Extract standardised fields from one Dice API job object.
    Returns None if required fields are missing.
    """
    job_id  = str(raw.get("id") or "").strip()
    title   = (raw.get("jobTitle")     or "").strip()
    company = (raw.get("companyName")  or "").strip()
    loc     = (raw.get("location")     or "").strip()
    emp     = (raw.get("employmentType") or "").strip()
    posted  = (raw.get("postedDate")   or "").strip()
    url     = (raw.get("applyUrl") or raw.get("jobDetailUrl") or "").strip()

    if not title:
        return None

    # Build a fallback URL from the job ID if none provided
    if not url and job_id:
        url = f"https://www.dice.com/job-detail/{job_id}"

    return {
        "job_id":  job_id,
        "title":   title,
        "company": company,
        "location": loc,
        "employment_type": emp,
        "posted_date": posted,
        "url": url,
    }


def _fetch_via_api(keyword: str) -> tuple[list[dict], bool]:
    """
    Paginate through the Dice API for `keyword`.
    Returns (jobs_list, api_ok).
    api_ok=False signals the caller to run the Playwright fallback instead.
    """
    all_jobs: list[dict] = []
    print(f"\n🔎  Dice API search: '{keyword}'")

    for page in range(1, MAX_PAGES + 1):
        raw_list = _fetch_page(keyword, page)
        if raw_list is None:
            return [], False   # 403 → trigger fallback
        if not raw_list:
            break              # empty page → no more results

        for raw in raw_list:
            job = _parse_api_job(raw)
            if job:
                all_jobs.append(job)

        print(f"   page {page}/{MAX_PAGES}: {len(raw_list)} results")
        if len(raw_list) < PAGE_SIZE:
            break   # last page

    return all_jobs, True


# ── Playwright fallback ────────────────────────────────────────────────────────

def _fetch_via_playwright(keyword: str, location: str = "United States") -> list[dict]:
    """
    Playwright fallback: scrape dice.com/jobs search results.
    Returns a list of job dicts in the same format as _parse_api_job().
    """
    import random
    import time
    from playwright.sync_api import sync_playwright

    encoded_kw  = keyword.replace(" ", "+")
    encoded_loc = location.replace(" ", "+")
    url         = f"{FALLBACK_URL}?q={encoded_kw}&location={encoded_loc}"
    print(f"\n🔎  Dice Playwright fallback: '{keyword}'")
    print(f"    → {url}")

    jobs: list[dict] = []
    seen_urls: set[str] = set()

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )
        ctx = browser.new_context(
            viewport={"width": 1440, "height": 900},
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/121.0.0.0 Safari/537.36"
            ),
        )
        ctx.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
        )
        page = ctx.new_page()

        try:
            page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        except Exception as e:
            print(f"   ⚠️  Navigation failed: {e}")
            browser.close()
            return []

        # Wait for job cards to hydrate
        for sel in ["[data-cy='card-title-link']", "a[id*='job']", "dhi-search-card"]:
            try:
                page.wait_for_selector(sel, timeout=12_000)
                break
            except Exception:
                pass

        try:
            for scroll_i in range(MAX_SCROLLS):
                # Collect job card anchor elements
                anchors = []
                for sel in [
                    "[data-cy='card-title-link']",
                    "a[href*='/job-detail/']",
                    "a[id*='job-']",
                ]:
                    try:
                        anchors = page.query_selector_all(sel)
                        if anchors:
                            break
                    except Exception:
                        pass

                print(f"   scroll {scroll_i + 1}/{MAX_SCROLLS}: {len(anchors)} anchors")

                for anchor in anchors:
                    try:
                        href  = (anchor.get_attribute("href") or "").strip()
                        title = (anchor.inner_text() or "").strip()
                        title = " ".join(title.split())

                        if not href or not title or len(title) < 3:
                            continue
                        if href.startswith("/"):
                            href = "https://www.dice.com" + href
                        if href in seen_urls:
                            continue
                        seen_urls.add(href)

                        # Try to grab company name from sibling element
                        company = ""
                        try:
                            company_el = anchor.evaluate(
                                """el => {
                                    let node = el.parentElement;
                                    for (let i = 0; i < 6; i++) {
                                        if (!node) break;
                                        const c = node.querySelector(
                                            '[data-cy=\"employer-name\"], '
                                            + '[class*=\"employer\"], [class*=\"company\"]'
                                        );
                                        if (c) return c.innerText.trim();
                                        node = node.parentElement;
                                    }
                                    return '';
                                }"""
                            )
                            company = (company_el or "").strip()
                        except Exception:
                            pass

                        jobs.append({
                            "job_id":          "",
                            "title":           title,
                            "company":         company,
                            "location":        "",
                            "employment_type": "",
                            "posted_date":     "",
                            "url":             href,
                        })

                        if len(jobs) >= MAX_CARDS:
                            return jobs

                    except Exception as e:
                        print(f"     ⚠️  anchor error: {e}")
                        continue

                page.evaluate("window.scrollBy(0, 1000)")
                time.sleep(random.uniform(0.9, 1.8))
        finally:
            browser.close()

    return jobs


# ── DB save ────────────────────────────────────────────────────────────────────

def _save_new_jobs(new_jobs: list[dict]) -> int:
    """Batch-insert jobs. Returns count actually saved."""
    saved = 0
    with get_db_context() as db:
        for job in new_jobs:
            ext_id = _make_external_id(
                job["job_id"], job["url"], job["company"], job["title"]
            )
            if db.query(Job).filter(Job.external_id == ext_id).first():
                continue   # concurrent-run guard
            db.add(Job(
                external_id   = ext_id,
                title         = job["title"][:500],
                company       = job["company"][:500],
                platform      = Platform.dice,
                url           = job["url"][:2000],
                location      = job["location"][:255],
                status        = "discovered",
                raw_metadata  = {
                    "employment_type": job.get("employment_type", ""),
                    "posted_date":     job.get("posted_date", ""),
                },
                first_seen_at = datetime.now(timezone.utc),
                last_seen_at  = datetime.now(timezone.utc),
            ))
            saved += 1
    return saved


# ── Core discovery loop ────────────────────────────────────────────────────────

def _discover(keyword: str, location: str = "United States") -> tuple[int, int, int, int]:
    """
    Run discovery for one keyword.  Tries the API first; falls back to
    Playwright on 403.

    Returns (total_fetched, passed_filters, new_saved, already_known).
    """
    # ── 1. Fetch ──────────────────────────────────────────────────────────────
    raw_jobs, api_ok = _fetch_via_api(keyword)
    if not api_ok:
        raw_jobs = _fetch_via_playwright(keyword, location)

    total_fetched = len(raw_jobs)

    # ── 2. Apply recency + relevance filters ──────────────────────────────────
    filtered: list[dict] = []
    for job in raw_jobs:
        if not _is_recent(job.get("posted_date", "")):
            continue
        if not _is_relevant(job["title"]):
            continue
        filtered.append(job)

    print(f"   {total_fetched} fetched  →  {len(filtered)} after filters")

    # ── 3. Split new vs already-known ─────────────────────────────────────────
    new_jobs: list[dict] = []
    already_known        = 0
    with get_db_context() as db:
        for job in filtered:
            ext_id = _make_external_id(
                job["job_id"], job["url"], job["company"], job["title"]
            )
            if db.query(Job).filter(Job.external_id == ext_id).first():
                already_known += 1
            else:
                new_jobs.append(job)

    # ── 4. Save ───────────────────────────────────────────────────────────────
    saved = _save_new_jobs(new_jobs)
    print(f"   {saved} new  |  {already_known} already known  ✅")

    return total_fetched, len(filtered), saved, already_known


# ── Endpoint-callable entry point ──────────────────────────────────────────────

def discover_for_endpoint(keyword: str, location: str = "United States") -> int:
    """
    Single-keyword Dice discovery.  Returns count of new jobs saved.
    Called from POST /discover and GET /discover/stream.
    """
    _ensure_dice_enum()

    _, _, saved, known = _discover(keyword, location)
    print(
        f"  [dice] keyword={keyword!r}  new={saved}  known={known}"
    )
    return saved


# ── Standalone entry point ─────────────────────────────────────────────────────

def run() -> None:
    _ensure_dice_enum()

    keyword = sys.argv[1] if len(sys.argv) > 1 else _DEFAULT_KEYWORD

    print("=" * 56)
    print("  Dice Discovery")
    print(f"  Keyword: {keyword!r}")
    print("=" * 56)

    total, filtered, saved, known = _discover(keyword)

    print()
    print("━" * 56)
    print(f"  Dice Discovery  keyword={keyword!r}")
    print(f"  {total:>4} fetched from API / Playwright")
    print(f"  {filtered:>4} passed filters (recency + relevance)")
    print(f"  {saved:>4} new saved")
    print(f"  {known:>4} already known")
    print("━" * 56)


if __name__ == "__main__":
    run()
