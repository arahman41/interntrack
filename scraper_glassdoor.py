"""
scraper_glassdoor.py — Glassdoor job discovery via Playwright.

Searches glassdoor.com/Job/jobs.htm for a keyword (nationwide US by default),
scrolls to load cards, extracts title / company / location / salary / url,
and saves every new job to the jobs table with platform="glassdoor",
status="discovered".

Salary estimates:
    Glassdoor shows estimated annual pay ranges on many cards (e.g. "$80K–$110K
    (Glassdoor est.)").  These are captured in the dedicated `salary_estimate`
    column added to the jobs table.  The column is created with an idempotent
    ALTER TABLE guard on first run.

Anti-bot notes:
    Glassdoor uses Cloudflare.  The scraper:
      • Hides the webdriver property
      • Sends a realistic User-Agent
      • Waits for human-like intervals between scrolls
      • Dismisses the OneTrust cookie banner before scraping
      • Skips past any login-wall overlay automatically
    A complete block is logged clearly so you can debug it; the scraper
    returns 0 instead of crashing.

Run:
    python scraper_glassdoor.py
    python scraper_glassdoor.py "data engineer intern"
"""

from __future__ import annotations

import hashlib
import os
import random
import re
import sys
import time
from datetime import datetime, timezone

from dotenv import load_dotenv
from playwright.sync_api import sync_playwright, Page, TimeoutError as PWTimeout

load_dotenv()

from database.db import get_db_context, engine   # noqa: E402
from database.models import Job, Platform, Candidate  # noqa: E402
from sqlalchemy import text                       # noqa: E402


# ── Config ─────────────────────────────────────────────────────────────────────

BASE_URL     = "https://www.glassdoor.com"
SEARCH_PATH  = "/Job/jobs.htm"
CANDIDATE_ID = int(os.getenv("CANDIDATE_ID", "1"))
MAX_SCROLLS  = 8     # scroll passes per search
MAX_CARDS    = 100   # hard cap per search

# Default keyword for standalone runs
_DEFAULT_KEYWORD = "software engineer intern"


# ── Schema guards ──────────────────────────────────────────────────────────────

def _ensure_glassdoor_enum() -> None:
    """Add 'glassdoor' to the PostgreSQL platform enum if missing. Idempotent."""
    try:
        with engine.connect().execution_options(
            isolation_level="AUTOCOMMIT"
        ) as conn:
            conn.execute(
                text("ALTER TYPE platform ADD VALUE IF NOT EXISTS 'glassdoor'")
            )
    except Exception:
        pass


def _ensure_salary_column() -> None:
    """
    Add salary_estimate VARCHAR(500) to the jobs table if it doesn't exist.
    Idempotent — safe to call on every run.
    """
    try:
        with engine.connect().execution_options(
            isolation_level="AUTOCOMMIT"
        ) as conn:
            conn.execute(
                text(
                    "ALTER TABLE jobs "
                    "ADD COLUMN IF NOT EXISTS salary_estimate VARCHAR(500)"
                )
            )
    except Exception:
        pass   # SQLite or column already present


# ── Browser factory ────────────────────────────────────────────────────────────

def _make_context(playwright):
    """Launch Chromium with realistic settings to reduce bot detection."""
    browser = playwright.chromium.launch(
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
        locale="en-US",
    )
    # Hide the webdriver property — Glassdoor checks for it
    ctx.add_init_script(
        "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
    )
    return browser, ctx


# ── Helpers ────────────────────────────────────────────────────────────────────

def _pause(min_ms: int = 800, max_ms: int = 2000) -> None:
    time.sleep(random.uniform(min_ms / 1000, max_ms / 1000))


def _dismiss_overlays(page: Page) -> None:
    """
    Dismiss the OneTrust cookie banner and any sign-in modals that Glassdoor
    shows to unauthenticated visitors.
    """
    candidates = [
        # OneTrust cookie consent (Glassdoor uses this)
        "#onetrust-accept-btn-handler",
        "[id*='onetrust-accept']",
        "button[id*='onetrust-accept']",
        # Generic accept variants
        "button:has-text('Accept All')",
        "button:has-text('Accept Cookies')",
        "button:has-text('I Accept')",
        # Glassdoor sign-in modal close
        "[alt='Close']",
        "button[class*='modal_closeIcon']",
        "[data-test='modal-close-btn']",
        # Generic close
        "button[aria-label='Close']",
        "button[aria-label='Dismiss']",
        "svg[aria-label='Close']",
    ]
    for sel in candidates:
        try:
            el = page.query_selector(sel)
            if el and el.is_visible():
                el.click()
                page.wait_for_timeout(500)
                return
        except Exception:
            continue


# ── External ID ────────────────────────────────────────────────────────────────

def _make_external_id(url: str, company: str, title: str) -> str:
    """
    Extract the Glassdoor job listing ID from the URL.
    Glassdoor URLs contain either:
      • ?jl=1234567               (query param)
      • _JV_IC12345_KO0,30.htm   (path-embedded)
      • jobListingId=1234567      (alternate param)

    Falls back to an MD5 of company+title if no numeric ID is found.
    """
    # jl= query param (most common)
    m = re.search(r"[?&]jl=(\d+)", url)
    if m:
        return f"glassdoor_{m.group(1)}"
    # jobListingId= param
    m = re.search(r"jobListingId=(\d+)", url)
    if m:
        return f"glassdoor_{m.group(1)}"
    # Large numeric in the path (Glassdoor listing IDs are 7–10 digits)
    m = re.search(r"[_\-/](\d{7,10})[_\-/.]", url)
    if m:
        return f"glassdoor_{m.group(1)}"
    # Fallback
    key = f"glassdoor::{company.lower().strip()}::{title.lower().strip()}"
    return "glassdoor_" + hashlib.md5(key.encode()).hexdigest()[:20]


# ── Navigation ─────────────────────────────────────────────────────────────────

def _build_url(keyword: str, location_id: int = 1) -> str:
    """
    Build the Glassdoor job search URL.
    locT=N  = Nationwide  |  locId=1 = United States
    """
    encoded = keyword.replace(" ", "+")
    return f"{BASE_URL}{SEARCH_PATH}?sc.keyword={encoded}&locT=N&locId={location_id}"


def _navigate(page: Page, keyword: str) -> bool:
    """
    Navigate to the Glassdoor search page and wait for job cards to appear.
    Returns False if navigation times out or Glassdoor blocks the request.
    """
    url = _build_url(keyword)
    print(f"\n🔎  Glassdoor discover: '{keyword}'")
    print(f"    → {url}")

    try:
        page.goto(url, wait_until="domcontentloaded", timeout=60_000)
    except Exception as e:
        print(f"   ⚠️  Navigation error: {e}")
        return False

    # Dismiss cookie banner immediately — must happen before selector wait
    _pause(800, 1500)
    _dismiss_overlays(page)
    _pause(600, 1000)

    # Wait for job listing cards
    for sel in ['[data-test="jobListing"]', '[data-test="job-title"]', ".JobCard_jobCardContainer__arYMu", "li[class*='JobsList']"]:
        try:
            page.wait_for_selector(sel, timeout=15_000)
            print(f"   ✅ Cards loaded (selector: {sel!r})")
            return True
        except PWTimeout:
            continue
        except Exception:
            continue

    # Check if we hit a bot-detection page
    content = page.content()
    if "captcha" in content.lower() or "blocked" in content.lower() or "cloudflare" in content.lower():
        print("   ❌ Glassdoor returned a bot-detection page — try again later")
        return False

    print("   ⚠️  No job cards found — page may be empty or structure changed")
    return False


# ── Selector probe ─────────────────────────────────────────────────────────────

def _probe_selectors(page: Page) -> None:
    """Log how many elements each key selector finds (first pass only)."""
    probes = [
        '[data-test="jobListing"]',
        '[data-test="job-title"]',
        '[data-test="employer-name"]',
        '[data-test="emp-location"]',
        '[data-test="detailSalary"]',
        "li[class*='JobsList']",
        "a[data-test='job-title']",
    ]
    print("   selector probe:")
    for sel in probes:
        try:
            n = len(page.query_selector_all(sel))
            print(f"     {sel!r:50s} → {n}")
        except Exception as e:
            print(f"     {sel!r:50s} → error: {e}")


# ── Card extraction ────────────────────────────────────────────────────────────

def _text(el, selectors: list[str]) -> str:
    """Return inner text of the first matching selector inside el, or ''."""
    for sel in selectors:
        try:
            node = el.query_selector(sel)
            if node:
                t = node.inner_text().strip()
                if t:
                    return t
        except Exception:
            continue
    return ""


def _href(el, selectors: list[str]) -> str:
    """Return the href of the first matching anchor inside el, or ''."""
    for sel in selectors:
        try:
            node = el.query_selector(sel)
            if node:
                h = (node.get_attribute("href") or "").strip()
                if h:
                    return h
        except Exception:
            continue
    return ""


# Selector fallback chains — Glassdoor rewrites class names on every deploy;
# data-test attrs are the most stable.
_TITLE_SELS   = ['[data-test="job-title"]', 'a[data-test="job-title"]',
                 "[class*='JobCard_seoLink']", "[class*='jobTitle']"]
_COMPANY_SELS = ['[data-test="employer-name"]', "[class*='EmployerProfile']",
                 "[class*='employerName']", "[class*='jobCard'] [class*='employer']"]
_LOCATION_SELS= ['[data-test="emp-location"]', "[class*='location']",
                 "[class*='JobCard_location']"]
_SALARY_SELS  = ['[data-test="detailSalary"]', "[class*='salary']",
                 "[class*='Salary']", "[class*='salaryEstimate']",
                 "[class*='JobCard_salaryEstimate']"]
_TITLE_HREF_SELS = ['[data-test="job-title"]', 'a[data-test="job-title"]',
                    "[class*='JobCard_seoLink']"]


def _extract_card(card) -> dict | None:
    """
    Extract fields from one [data-test="jobListing"] element.
    Returns None if title or URL cannot be found.
    """
    try:
        title   = _text(card, _TITLE_SELS)
        company = _text(card, _COMPANY_SELS)
        location= _text(card, _LOCATION_SELS)
        salary  = _text(card, _SALARY_SELS)
        href    = _href(card, _TITLE_HREF_SELS)

        if not title or not href:
            return None

        # Normalise relative URLs
        if href.startswith("/"):
            href = BASE_URL + href
        elif not href.startswith("http"):
            href = BASE_URL + "/" + href.lstrip("/")

        if not company:
            company = "Unknown Company"

        return {
            "title":    title,
            "company":  company,
            "location": location,
            "salary":   salary,
            "url":      href,
        }
    except Exception as e:
        print(f"   ⚠️  Card parse error: {e}")
        return None


# ── Scroll loop ────────────────────────────────────────────────────────────────

_CARD_CONTAINER_SELS = [
    '[data-test="jobListing"]',
    "li[class*='JobsList']",
    "[class*='JobCard_jobCardContainer']",
    "[class*='JobCard']",
]


def _collect_cards(page: Page, max_count: int) -> list[dict]:
    """
    Scroll through the page, extract job cards on each pass.
    Deduplicates by URL across all scroll passes.
    Returns a list of job dicts.
    """
    all_jobs: dict[str, dict] = {}   # url → job dict

    for scroll_i in range(MAX_SCROLLS):
        if scroll_i == 0:
            _probe_selectors(page)

        _dismiss_overlays(page)

        # Find card-level elements
        card_els: list = []
        for sel in _CARD_CONTAINER_SELS:
            try:
                card_els = page.query_selector_all(sel)
                if card_els:
                    break
            except Exception:
                continue

        print(f"   scroll {scroll_i + 1}/{MAX_SCROLLS}: "
              f"{len(card_els)} cards visible  |  {len(all_jobs)} unique so far")

        for card in card_els:
            job = _extract_card(card)
            if job and job["url"] not in all_jobs:
                all_jobs[job["url"]] = job
                if len(all_jobs) >= max_count:
                    return list(all_jobs.values())

        # Scroll down and wait for lazy loading
        page.evaluate("window.scrollBy(0, 1200)")
        _pause(900, 1800)

        # Dismiss any sign-in modal that appears after scrolling
        _dismiss_overlays(page)

    return list(all_jobs.values())


# ── DB save ────────────────────────────────────────────────────────────────────

def _save_new_jobs(new_jobs: list[dict]) -> int:
    """
    Batch-insert jobs that passed the new/known split.
    Saves salary_estimate into the dedicated column as well as raw_metadata.
    Returns the count actually saved.
    """
    saved = 0
    with get_db_context() as db:
        for job in new_jobs:
            ext_id = _make_external_id(job["url"], job["company"], job["title"])
            if db.query(Job).filter(Job.external_id == ext_id).first():
                continue   # concurrent-run guard

            row = Job(
                external_id   = ext_id,
                title         = job["title"][:500],
                company       = job["company"][:500],
                platform      = Platform.glassdoor,
                url           = job["url"][:2000],
                location      = job.get("location", "")[:255],
                status        = "discovered",
                raw_metadata  = {"salary_estimate": job.get("salary", "")},
                first_seen_at = datetime.now(timezone.utc),
                last_seen_at  = datetime.now(timezone.utc),
            )

            # Write to the dedicated column if it exists on this model instance
            if job.get("salary"):
                try:
                    setattr(row, "salary_estimate", job["salary"][:500])
                except Exception:
                    pass   # column not yet reflected in ORM — metadata has it

            db.add(row)
            saved += 1

            if job.get("salary"):
                print(f"     + {job['title'][:42]!r:44s} @ {job['company'][:24]!r}"
                      f"  {job['salary']}")
            else:
                print(f"     + {job['title'][:42]!r:44s} @ {job['company'][:24]!r}")

    return saved


# ── Core discover loop ─────────────────────────────────────────────────────────

def discover_glassdoor(page: Page, keyword: str) -> tuple[int, int]:
    """
    Navigate to Glassdoor, collect job cards, save new ones.
    Returns (total_seen, total_new).
    """
    if not _navigate(page, keyword):
        return 0, 0

    cards = _collect_cards(page, max_count=MAX_CARDS)
    print(f"   {len(cards)} unique cards collected")

    # Split new vs already-known
    new_jobs: list[dict] = []
    already_known        = 0
    with get_db_context() as db:
        for job in cards:
            ext_id = _make_external_id(job["url"], job["company"], job["title"])
            if db.query(Job).filter(Job.external_id == ext_id).first():
                already_known += 1
            else:
                new_jobs.append(job)

    print(f"   {len(new_jobs)} new  |  {already_known} already known")

    saved = _save_new_jobs(new_jobs)
    print(f"   ✅ Saved {saved} new jobs")
    return len(cards), saved


# ── Endpoint-callable entry point ──────────────────────────────────────────────

def discover_for_endpoint(keyword: str, location: str = "United States") -> int:
    """
    Single-keyword Glassdoor search via Playwright.  Returns count of new jobs saved.
    Called from POST /discover and GET /discover/stream.

    `location` is accepted for API signature consistency.  Glassdoor's location
    filtering uses numeric city IDs — for now we default to locId=1 (US nationwide)
    and rely on the keyword to narrow scope.
    """
    _ensure_glassdoor_enum()
    _ensure_salary_column()

    with sync_playwright() as p:
        browser, ctx = _make_context(p)
        page         = ctx.new_page()
        saved        = 0
        try:
            _, saved = discover_glassdoor(page, keyword)
        finally:
            browser.close()

    print(f"  [glassdoor] {saved} new jobs saved (keyword={keyword!r})")
    return saved


# ── Entry point (standalone run) ───────────────────────────────────────────────

def run() -> None:
    _ensure_glassdoor_enum()
    _ensure_salary_column()

    # Keyword from CLI arg or candidate DB record or hardcoded default
    keyword = None
    if len(sys.argv) > 1:
        keyword = sys.argv[1]
    else:
        with get_db_context() as db:
            candidate = db.query(Candidate).filter(Candidate.id == CANDIDATE_ID).first()
            if candidate:
                print(f"👤  {candidate.first_name} {candidate.last_name}")
                keyword = (candidate.search_queries or [_DEFAULT_KEYWORD])[0]
            else:
                print(f"⚠️  Candidate {CANDIDATE_ID} not found")
                keyword = _DEFAULT_KEYWORD

    with sync_playwright() as p:
        browser, ctx = _make_context(p)
        page         = ctx.new_page()
        try:
            total_seen, total_new = discover_glassdoor(page, keyword)
        finally:
            browser.close()

    print()
    print("━" * 52)
    print(f"Glassdoor Discovery  keyword={keyword!r}")
    print(f"  👁 {total_seen} seen  ✅ {total_new} new saved")
    print("━" * 52)


if __name__ == "__main__":
    run()
