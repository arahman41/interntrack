"""
scraper_weworkremotely.py — We Work Remotely job discovery via requests + BeautifulSoup.

No login required.  The search results page is server-rendered HTML — no JS
needed, so Playwright is overkill.  One HTTP GET per keyword.

Base URL:
    https://weworkremotely.com/remote-jobs/search?term={keyword}

HTML structure:
    section.jobs article li   ← each li is one job card
      a[href]                 ← relative URL, e.g. /remote-jobs/listings/12345
      span.title              ← job title
      span.company            ← company name
      span.region             ← location / region label

Run:
    python scraper_weworkremotely.py
    python scraper_weworkremotely.py "SDET intern"
"""

from __future__ import annotations

import hashlib
import sys
from datetime import datetime, timezone
from typing import Optional

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv

load_dotenv()

from database.db import get_db_context, engine   # noqa: E402
from database.models import Job, Platform         # noqa: E402
from sqlalchemy import text                       # noqa: E402


# ── Config ─────────────────────────────────────────────────────────────────────

BASE_URL         = "https://weworkremotely.com"
SEARCH_PATH      = "/remote-jobs/search"
REQUEST_TIMEOUT  = 20

_DEFAULT_KEYWORD = "software engineer intern"

# Title must contain at least one of these (case-insensitive) to be saved
_TITLE_KEYWORDS = (
    "intern", "junior", "engineer", "developer", "sdet", "qa",
    "analyst", "data", "ml", "ai", "python",
)


# ── Schema guard ───────────────────────────────────────────────────────────────

def _ensure_weworkremotely_enum() -> None:
    """Add 'weworkremotely' to the PostgreSQL platform enum if missing. Idempotent."""
    try:
        with engine.connect().execution_options(
            isolation_level="AUTOCOMMIT"
        ) as conn:
            conn.execute(
                text("ALTER TYPE platform ADD VALUE IF NOT EXISTS 'weworkremotely'")
            )
    except Exception:
        pass   # value already present or non-PostgreSQL environment


# ── Relevance filter ───────────────────────────────────────────────────────────

def _is_relevant(title: str) -> bool:
    """Return True if title contains at least one keyword from _TITLE_KEYWORDS."""
    tl = title.lower()
    return any(kw in tl for kw in _TITLE_KEYWORDS)


# ── External ID ────────────────────────────────────────────────────────────────

def _make_external_id(url: str, company: str, title: str) -> str:
    """
    Prefer the numeric listing ID embedded in the URL path:
        /remote-jobs/listings/12345  →  weworkremotely_12345

    Falls back to a short MD5 of company+title.
    """
    import re
    m = re.search(r"/listings/(\d+)", url)
    if m:
        return f"weworkremotely_{m.group(1)}"
    key = f"weworkremotely::{company.lower().strip()}::{title.lower().strip()}"
    return "weworkremotely_" + hashlib.md5(key.encode()).hexdigest()[:20]


# ── Fetch + parse ──────────────────────────────────────────────────────────────

def _fetch_jobs(keyword: str) -> list[dict]:
    """
    Fetch the WWR search results page for `keyword` and parse job cards.
    Returns a list of raw job dicts (title, company, location, url).
    Returns [] on any network or parse error.
    """
    url = f"{BASE_URL}{SEARCH_PATH}"
    print(f"\n🔎  We Work Remotely search: '{keyword}'")
    print(f"    → {url}?term={keyword}")

    try:
        resp = requests.get(
            url,
            params={"term": keyword},
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=REQUEST_TIMEOUT,
        )
        resp.raise_for_status()
    except Exception as e:
        print(f"   ⚠️  Request failed: {e}")
        return []

    soup = BeautifulSoup(resp.text, "html.parser")

    jobs: list[dict] = []
    seen_urls: set[str] = set()

    # Each job is an <li> inside section.jobs article
    for li in soup.select("section.jobs article li"):
        try:
            anchor = li.find("a", href=True)
            if not anchor:
                continue

            href = anchor["href"].strip()
            if not href:
                continue

            # Skip non-listing links (e.g. category anchors with no path depth)
            if href in ("/", "") or "listings" not in href:
                continue

            full_url = BASE_URL + href if href.startswith("/") else href

            if full_url in seen_urls:
                continue
            seen_urls.add(full_url)

            title   = (anchor.find("span", class_="title")   or anchor).get_text(strip=True)
            company = (anchor.find("span", class_="company") or anchor).get_text(strip=True)
            region  = (anchor.find("span", class_="region")  or anchor).get_text(strip=True)

            # Skip cards that parsed as empty — likely dividers or ads
            if not title or len(title) < 3:
                continue

            jobs.append({
                "title":    title,
                "company":  company,
                "location": region,
                "url":      full_url,
            })

        except Exception as e:
            print(f"     ⚠️  card parse error: {e}")
            continue

    print(f"   {len(jobs)} job cards parsed")
    return jobs


# ── DB save ────────────────────────────────────────────────────────────────────

def _save_new_jobs(new_jobs: list[dict]) -> int:
    """Batch-insert jobs that are new. Returns count actually saved."""
    saved = 0
    with get_db_context() as db:
        for job in new_jobs:
            ext_id = _make_external_id(job["url"], job["company"], job["title"])
            if db.query(Job).filter(Job.external_id == ext_id).first():
                continue   # concurrent-run guard
            db.add(Job(
                external_id   = ext_id,
                title         = job["title"][:500],
                company       = job["company"][:500],
                platform      = Platform.weworkremotely,
                url           = job["url"][:2000],
                location      = job["location"][:255],
                status        = "discovered",
                first_seen_at = datetime.now(timezone.utc),
                last_seen_at  = datetime.now(timezone.utc),
            ))
            saved += 1
    return saved


# ── Core discovery ─────────────────────────────────────────────────────────────

def _discover(keyword: str) -> tuple[int, int, int, int]:
    """
    Search WWR for `keyword`, filter by title relevance, and save new jobs.
    Returns (total_found, matched, new_saved, already_known).
    """
    raw_jobs = _fetch_jobs(keyword)
    total    = len(raw_jobs)

    # Relevance filter
    matched_jobs = [j for j in raw_jobs if _is_relevant(j["title"])]
    matched      = len(matched_jobs)
    print(f"   {matched}/{total} passed relevance filter")

    # Split new vs already-known
    new_jobs: list[dict] = []
    already_known        = 0
    with get_db_context() as db:
        for job in matched_jobs:
            ext_id = _make_external_id(job["url"], job["company"], job["title"])
            if db.query(Job).filter(Job.external_id == ext_id).first():
                already_known += 1
            else:
                new_jobs.append(job)

    saved = _save_new_jobs(new_jobs)
    print(f"   {saved} new  |  {already_known} already known  ✅")

    return total, matched, saved, already_known


# ── Endpoint-callable entry point ──────────────────────────────────────────────

def discover_for_endpoint(keyword: str, location: str = "Remote") -> int:
    """
    Single-keyword WWR search.  Returns count of new jobs saved.
    Called from POST /discover and GET /discover/stream.

    `location` is accepted for API signature compatibility but WWR is
    remote-only by definition — it is not used in the query.
    """
    _ensure_weworkremotely_enum()

    _, _, saved, known = _discover(keyword)
    print(f"  [weworkremotely] keyword={keyword!r}  new={saved}  known={known}")
    return saved


# ── Standalone entry point ─────────────────────────────────────────────────────

def run() -> None:
    _ensure_weworkremotely_enum()

    keyword = sys.argv[1] if len(sys.argv) > 1 else _DEFAULT_KEYWORD

    print("=" * 56)
    print("  We Work Remotely Discovery")
    print(f"  Keyword: {keyword!r}")
    print("=" * 56)

    total, matched, saved, known = _discover(keyword)

    print()
    print("━" * 56)
    print(f"  We Work Remotely  keyword={keyword!r}")
    print(f"  {total:>4} jobs found on page")
    print(f"  {matched:>4} matched keyword filter")
    print(f"  {saved:>4} new saved")
    print(f"  {known:>4} already known")
    print("━" * 56)


if __name__ == "__main__":
    run()
