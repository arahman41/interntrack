"""
scraper_aijobs.py — AIJobs.net discovery via requests + BeautifulSoup (Playwright fallback).

AIJobs.net is a server-rendered job board focused on AI/ML roles.
Two URL passes are made per keyword:
  1. General search:    https://aijobs.net/jobs/?search={keyword}
  2. Internship filter: https://aijobs.net/jobs/?search={keyword}&type=internship

Strategy:
  • Try requests + BeautifulSoup first (fast, no browser overhead).
  • If the response HTML contains fewer than 2 job cards, fall back to
    Playwright — some pages rely on JS hydration for initial content.

Card selectors tried in order (first that yields results wins):
  .job-card
  article.job
  div[class*="job-item"]
  div[class*="job-listing"]
  li[class*="job"]

Per card:
  title    — h2 / h3, or [class*="title"]
  company  — [class*="company"] / [class*="employer"] / [class*="org"]
  location — [class*="location"] / [class*="place"] / [class*="region"]
  url      — anchor href (relative → prepend "https://aijobs.net")
  tags     — any [class*="tag"] / [class*="skill"] spans

Relevance filter (title OR tags must match):
  intern, engineer, developer, ml, ai, python, data, sdet, qa, backend

Run:
    python scraper_aijobs.py
    python scraper_aijobs.py "machine learning intern"
"""

from __future__ import annotations

import hashlib
import re
import sys
import time
from datetime import datetime, timezone
from typing import Optional

import requests
from bs4 import BeautifulSoup, Tag
from dotenv import load_dotenv

load_dotenv()

from database.db import get_db_context, engine   # noqa: E402
from database.models import Job, Platform         # noqa: E402
from sqlalchemy import text                       # noqa: E402


# ── Config ─────────────────────────────────────────────────────────────────────

BASE_URL         = "https://aijobs.net"
SEARCH_PATH      = "/jobs/"
REQUEST_TIMEOUT  = 15
MIN_BS4_CARDS    = 2      # fall back to Playwright if fewer cards found
MAX_SCROLLS      = 6      # Playwright scroll passes per URL

_DEFAULT_KEYWORD = "AI engineer intern"

# Title or tags must contain at least one of these (case-insensitive)
_RELEVANCE_KEYWORDS = (
    "intern", "engineer", "developer", "ml", "ai", "python",
    "data", "sdet", "qa", "backend",
)

# Card container selectors — tried in order; first hit wins
_CARD_SELECTORS = [
    ".job-card",
    "article.job",
    "div[class*='job-item']",
    "div[class*='job-listing']",
    "li[class*='job']",
]

# Per-field sub-selectors — multiple candidates, first non-empty text wins
_TITLE_SELS   = ["h2", "h3", "[class*='title']", "[class*='position']", "[class*='role']"]
_COMPANY_SELS = ["[class*='company']", "[class*='employer']", "[class*='org']", "[class*='firm']"]
_LOC_SELS     = ["[class*='location']", "[class*='place']", "[class*='region']", "[class*='city']"]
_TAG_SELS     = ["[class*='tag']", "[class*='skill']", "[class*='badge']", "[class*='tech']"]


# ── Schema guard ───────────────────────────────────────────────────────────────

def _ensure_aijobs_enum() -> None:
    """Add 'aijobs' to the PostgreSQL platform enum if missing. Idempotent."""
    try:
        with engine.connect().execution_options(
            isolation_level="AUTOCOMMIT"
        ) as conn:
            conn.execute(
                text("ALTER TYPE platform ADD VALUE IF NOT EXISTS 'aijobs'")
            )
    except Exception:
        pass


# ── Relevance filter ───────────────────────────────────────────────────────────

def _is_relevant(title: str, tags: list[str]) -> bool:
    """Return True if title or any tag contains a relevance keyword."""
    combined = (title + " " + " ".join(tags)).lower()
    return any(kw in combined for kw in _RELEVANCE_KEYWORDS)


# ── External ID ────────────────────────────────────────────────────────────────

def _make_external_id(url: str, company: str, title: str) -> str:
    """
    Extract a numeric or slug ID from the URL path when possible:
        /job/12345-senior-ml-engineer  →  aijobs_12345

    Falls back to MD5 of company+title.
    """
    m = re.search(r"/jobs?/(\d+)", url)
    if m:
        return f"aijobs_{m.group(1)}"
    # Slug-only path: /job/company-title-slug — use the full slug
    m2 = re.search(r"/jobs?/([a-z0-9\-]{5,})", url)
    if m2:
        slug = m2.group(1)[:40]
        return f"aijobs_{slug}"
    key = f"aijobs::{company.lower().strip()}::{title.lower().strip()}"
    return "aijobs_" + hashlib.md5(key.encode()).hexdigest()[:20]


# ── BeautifulSoup helpers ──────────────────────────────────────────────────────

def _first_text(container: Tag, selectors: list[str]) -> str:
    """Try each CSS selector; return the first non-empty text found."""
    for sel in selectors:
        try:
            el = container.select_one(sel)
            if el:
                t = el.get_text(strip=True)
                if t:
                    return t
        except Exception:
            continue
    return ""


def _all_tags(container: Tag) -> list[str]:
    """Collect all skill / tag label texts from a card."""
    tags: list[str] = []
    for sel in _TAG_SELS:
        try:
            for el in container.select(sel):
                t = el.get_text(strip=True)
                if t and len(t) < 40:
                    tags.append(t)
        except Exception:
            continue
    return list(dict.fromkeys(tags))   # deduplicate, preserve order


def _parse_card_bs4(card: Tag) -> Optional[dict]:
    """Extract job fields from one BeautifulSoup card element."""
    # URL — prefer an anchor with /job or /jobs in href
    anchor = card.find("a", href=re.compile(r"/jobs?/"))
    if not anchor:
        anchor = card.find("a", href=True)
    if not anchor:
        return None

    href = (anchor.get("href") or "").strip()
    if not href:
        return None
    if href.startswith("/"):
        href = BASE_URL + href
    elif not href.startswith("http"):
        return None

    title   = _first_text(card, _TITLE_SELS) or anchor.get_text(strip=True)
    company = _first_text(card, _COMPANY_SELS)
    loc     = _first_text(card, _LOC_SELS)
    tags    = _all_tags(card)

    if not title or len(title) < 3:
        return None

    return {
        "title":    " ".join(title.split()),
        "company":  company,
        "location": loc,
        "url":      href,
        "tags":     tags,
    }


def _cards_from_soup(soup: BeautifulSoup) -> list[dict]:
    """
    Try each card selector in order.  Return parsed cards from the first
    selector that yields at least one result.
    """
    for sel in _CARD_SELECTORS:
        try:
            elements = soup.select(sel)
        except Exception:
            continue
        if not elements:
            continue

        jobs: list[dict] = []
        seen: set[str]   = set()
        for el in elements:
            job = _parse_card_bs4(el)
            if job and job["url"] not in seen:
                seen.add(job["url"])
                jobs.append(job)
        if jobs:
            return jobs

    return []


# ── requests + BeautifulSoup fetch ────────────────────────────────────────────

def _fetch_bs4(url: str) -> list[dict]:
    """
    GET `url`, parse with BeautifulSoup, return job list.
    Returns [] on network error.
    """
    try:
        resp = requests.get(
            url,
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=REQUEST_TIMEOUT,
        )
        resp.raise_for_status()
    except Exception as e:
        print(f"   ⚠️  requests error: {e}")
        return []

    soup = BeautifulSoup(resp.text, "html.parser")
    jobs = _cards_from_soup(soup)
    return jobs


# ── Playwright fallback ────────────────────────────────────────────────────────

def _fetch_playwright(url: str) -> list[dict]:
    """
    Headless Chromium fallback for JS-rendered pages.
    Scrolls MAX_SCROLLS times, collecting cards after each scroll.
    Returns a deduplicated list of job dicts.
    """
    import random
    from playwright.sync_api import sync_playwright

    print(f"   ↩  Playwright fallback for: {url}")
    jobs: list[dict]  = []
    seen: set[str]    = set()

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
            print(f"   ⚠️  Playwright navigation failed: {e}")
            browser.close()
            return []

        # Wait for any card-like selector to appear
        for sel in _CARD_SELECTORS + ["a[href*='/job']"]:
            try:
                page.wait_for_selector(sel, timeout=10_000)
                break
            except Exception:
                pass

        for scroll_i in range(MAX_SCROLLS):
            html  = page.content()
            soup  = BeautifulSoup(html, "html.parser")
            batch = _cards_from_soup(soup)

            # Also scan raw anchors if structured selectors found nothing
            if not batch:
                for anchor in page.query_selector_all("a[href*='/job']"):
                    try:
                        href  = (anchor.get_attribute("href") or "").strip()
                        title = (anchor.inner_text() or "").strip()
                        title = " ".join(title.split())
                        if not href or not title or len(title) < 3:
                            continue
                        if href.startswith("/"):
                            href = BASE_URL + href
                        batch.append({
                            "title": title, "company": "",
                            "location": "", "url": href, "tags": [],
                        })
                    except Exception:
                        continue

            for job in batch:
                if job["url"] not in seen:
                    seen.add(job["url"])
                    jobs.append(job)

            print(f"   scroll {scroll_i + 1}/{MAX_SCROLLS}: {len(jobs)} unique so far")
            page.evaluate("window.scrollBy(0, 900)")
            time.sleep(random.uniform(0.8, 1.5))

        browser.close()

    return jobs


# ── Per-URL fetch (BS4 → Playwright) ──────────────────────────────────────────

def _fetch_url(url: str) -> list[dict]:
    """
    Attempt BS4 first.  If fewer than MIN_BS4_CARDS are found, run Playwright.
    """
    jobs = _fetch_bs4(url)
    if len(jobs) < MIN_BS4_CARDS:
        print(f"   ℹ  BS4 found {len(jobs)} card(s) — switching to Playwright")
        jobs = _fetch_playwright(url)
    return jobs


# ── DB save ────────────────────────────────────────────────────────────────────

def _save_new_jobs(new_jobs: list[dict]) -> int:
    """Batch-insert new jobs. Returns count actually saved."""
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
                platform      = Platform.aijobs,
                url           = job["url"][:2000],
                location      = job["location"][:255],
                status        = "discovered",
                raw_metadata  = {"tags": job.get("tags", [])},
                first_seen_at = datetime.now(timezone.utc),
                last_seen_at  = datetime.now(timezone.utc),
            ))
            saved += 1
    return saved


# ── Core discovery ─────────────────────────────────────────────────────────────

def _discover(keyword: str) -> tuple[int, int, int, int]:
    """
    Run two URL passes for `keyword`:
      1. General search
      2. &type=internship (dedicated intern listings)

    Merges results, deduplicates by URL, applies relevance filter, saves new.
    Returns (total_found, matched, new_saved, already_known).
    """
    encoded = keyword.replace(" ", "+")
    urls = [
        f"{BASE_URL}{SEARCH_PATH}?search={encoded}",
        f"{BASE_URL}{SEARCH_PATH}?search={encoded}&type=internship",
    ]

    all_jobs: list[dict] = []
    seen_urls: set[str]  = set()

    for url in urls:
        print(f"\n🔎  AI Jobs: {url}")
        batch = _fetch_url(url)
        print(f"   {len(batch)} cards from this pass")
        for job in batch:
            if job["url"] not in seen_urls:
                seen_urls.add(job["url"])
                all_jobs.append(job)

    total = len(all_jobs)
    print(f"\n   {total} unique jobs across both passes")

    # Relevance filter
    matched_jobs = [j for j in all_jobs if _is_relevant(j["title"], j.get("tags", []))]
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
    Single-keyword AIJobs discovery.  Returns count of new jobs saved.
    Called from POST /discover and GET /discover/stream.
    """
    _ensure_aijobs_enum()

    _, _, saved, known = _discover(keyword)
    print(f"  [aijobs] keyword={keyword!r}  new={saved}  known={known}")
    return saved


# ── Standalone entry point ─────────────────────────────────────────────────────

def run() -> None:
    _ensure_aijobs_enum()

    keyword = sys.argv[1] if len(sys.argv) > 1 else _DEFAULT_KEYWORD

    print("=" * 56)
    print("  AI Jobs Discovery")
    print(f"  Keyword: {keyword!r}")
    print("=" * 56)

    total, matched, saved, known = _discover(keyword)

    print()
    print("━" * 56)
    print(f"  AI Jobs  keyword={keyword!r}")
    print(f"  {total:>4} jobs found (both passes)")
    print(f"  {matched:>4} matched relevance filter")
    print(f"  {saved:>4} new saved")
    print(f"  {known:>4} already known")
    print("━" * 56)


if __name__ == "__main__":
    run()
