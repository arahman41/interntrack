"""
scraper_builtin.py — Built In NYC job discovery via Playwright.

Searches builtin.com/jobs for each configured query (filtered to NYC),
scrolls to load cards, extracts title / company / location / salary / url,
and saves every new job to the jobs table with platform="builtin",
status="discovered".  No application is ever submitted — pure discovery.

Run:
    python scraper_builtin.py

Built In is public — no login required to browse job listings.

Salary:
    Built In is one of the few aggregators that openly shows pay ranges on the
    listing card (e.g. "$80K – $120K").  The scraper captures this and stores
    it in raw_metadata["salary"] for reference in scoring / display.
"""

import hashlib
import os
import random
import re
import time
from datetime import datetime, timezone

from dotenv import load_dotenv
from playwright.sync_api import sync_playwright, Page

load_dotenv()

from database.db import get_db_context, engine   # noqa: E402
from database.models import Job, Platform, Candidate  # noqa: E402
from sqlalchemy import text                       # noqa: E402


# ── Config ─────────────────────────────────────────────────────────────────────

BASE_URL      = "https://builtin.com"
CITY_FILTER   = "New+York"       # city= query param for Built In NYC
CANDIDATE_ID  = int(os.getenv("CANDIDATE_ID", "1"))
MAX_SCROLLS   = 8                # scroll passes per query
MAX_CARDS     = 150              # hard cap per query


# ── Schema guard ───────────────────────────────────────────────────────────────

def _ensure_builtin_enum() -> None:
    """Add 'builtin' to the PostgreSQL platform enum if missing. Idempotent."""
    try:
        with engine.connect().execution_options(
            isolation_level="AUTOCOMMIT"
        ) as conn:
            conn.execute(
                text("ALTER TYPE platform ADD VALUE IF NOT EXISTS 'builtin'")
            )
    except Exception:
        pass   # value already present or non-PostgreSQL environment


# ── Browser factory ────────────────────────────────────────────────────────────

def _make_context(playwright):
    """Launch Chromium with human-like settings."""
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
    )
    ctx.add_init_script(
        "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
    )
    return browser, ctx


# ── Human-like helpers ─────────────────────────────────────────────────────────

def _pause(min_ms: int = 800, max_ms: int = 2000) -> None:
    time.sleep(random.uniform(min_ms / 1000, max_ms / 1000))


def _dismiss_overlays(page: Page) -> None:
    """Dismiss cookie banners and modals Built In may show."""
    candidates = [
        "button:has-text('Accept All')",
        "button:has-text('Accept Cookies')",
        "button:has-text('Accept')",
        "button[aria-label='Close']",
        "button[aria-label='Dismiss']",
        "[class*='modal'] button[class*='close']",
        "[class*='Modal'] button[class*='close']",
        "button:has-text('No thanks')",
        "button:has-text('Continue')",
    ]
    for sel in candidates:
        try:
            el = page.query_selector(sel)
            if el and el.is_visible():
                el.click()
                page.wait_for_timeout(400)
                return
        except Exception:
            continue


# ── External ID ────────────────────────────────────────────────────────────────

def _make_external_id(url: str, company: str, title: str) -> str:
    """
    Prefer the numeric Built In job ID from the URL:
        /job/backend-engineer/123456  →  builtin_123456

    Falls back to an MD5 of company+title when the URL has no numeric ID.
    """
    m = re.search(r"/(\d{4,})", url)
    if m:
        return f"builtin_{m.group(1)}"
    key = f"builtin::{company.lower().strip()}::{title.lower().strip()}"
    return "builtin_" + hashlib.md5(key.encode()).hexdigest()[:20]


# ── Selector probe ─────────────────────────────────────────────────────────────

#  Built In uses React + dynamically-generated class names that change on each
#  deploy.  The most stable handles are:
#    • article[data-id]              — stable data attribute on job cards
#    • .job-boundingbox              — wrapping container used historically
#    • .jobs-list article            — list + semantic element combo
#    • a[href*="/job/"]              — title anchors (always present)
#
#  Strategy: try card-level selectors first; if none match, fall back to
#  scanning all title anchors and walking up the DOM for context.

_CARD_SELECTORS = [
    "article[data-id]",
    "[data-id][class*='job']",
    ".job-boundingbox",
    ".jobs-list article",
    "[class*='JobCard']",
    "[class*='job-card']",
    "[class*='ListingCard']",
    # Broadest fallback — any anchor whose href contains /job/
    "a[href*='/job/']",
]

_TITLE_SELECTORS   = ["h2", ".job-title", "[class*='job-title']", "[class*='JobTitle']"]
_COMPANY_SELECTORS = [".company-title", ".company-name", "[class*='company-title']",
                      "[class*='CompanyName']", "[class*='company-name']"]
_LOCATION_SELECTORS = [".location", "[class*='location']", "[class*='Location']",
                       "[data-id='job-location']"]
_SALARY_SELECTORS   = [".compensation", "[class*='compensation']", "[class*='Compensation']",
                       "[class*='salary']", "[class*='Salary']", "[data-id='compensation']"]


def _probe_selectors(page: Page) -> None:
    """Print how many elements each card selector finds (debug probe)."""
    print("   selector probe:")
    for sel in _CARD_SELECTORS:
        try:
            n = len(page.query_selector_all(sel))
            print(f"     {sel!r:55s} → {n}")
        except Exception as e:
            print(f"     {sel!r:55s} → error: {e}")


# ── JS card-context extractor ──────────────────────────────────────────────────

_CARD_CONTEXT_JS = """
el => {
    /*
     * Walk up at most 12 parent nodes from the title anchor.
     * At each level look for:
     *   company  — .company-title, .company-name, or any sibling link text
     *   location — .location or any element whose text looks like a place/remote
     *   salary   — .compensation or any element whose text contains "$" + digits
     */
    function getText(root, selectors) {
        for (const sel of selectors) {
            try {
                const el = root.querySelector(sel);
                if (el) {
                    const t = el.innerText.trim();
                    if (t) return t;
                }
            } catch(e) {}
        }
        return '';
    }

    let node = el.parentElement;
    for (let i = 0; i < 12; i++) {
        if (!node) break;

        const company = getText(node, [
            '.company-title', '.company-name',
            '[class*="company-title"]', '[class*="CompanyName"]',
            '[class*="company-name"]',
        ]);
        if (!company) { node = node.parentElement; continue; }

        const location = getText(node, [
            '.location', '[class*="location"]', '[class*="Location"]',
            '[data-id="job-location"]',
        ]);

        const salary = getText(node, [
            '.compensation', '[class*="compensation"]',
            '[class*="Compensation"]', '[class*="salary"]',
            '[class*="Salary"]', '[data-id="compensation"]',
        ]);

        return { company, location, salary };
    }
    return { company: '', location: '', salary: '' };
}
"""


# ── Card extraction ────────────────────────────────────────────────────────────

def _text_from(el, selectors: list[str]) -> str:
    """Return inner text of the first visible matching selector inside el."""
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


def _collect_cards_from_articles(page: Page, card_sel: str, max_count: int) -> list[dict]:
    """
    Extract job data from structured article/card elements.
    Used when a card-level selector actually matches.
    """
    seen_urls: set[str] = set()
    jobs: list[dict]    = []

    cards = page.query_selector_all(card_sel)
    for card in cards:
        if len(jobs) >= max_count:
            break
        try:
            # Title anchor — href is the job URL
            anchor = card.query_selector("a[href*='/job/']") or card.query_selector("a[href]")
            if not anchor:
                continue

            href = (anchor.get_attribute("href") or "").strip()
            if not href:
                continue
            if href.startswith("/"):
                href = BASE_URL + href
            if "/job/" not in href:
                continue
            if href in seen_urls:
                continue

            # Title
            title = _text_from(card, _TITLE_SELECTORS)
            if not title:
                title = (anchor.inner_text() or "").strip()
            title = " ".join(title.split())
            if not title or len(title) < 3:
                continue

            seen_urls.add(href)

            company  = _text_from(card, _COMPANY_SELECTORS)
            location = _text_from(card, _LOCATION_SELECTORS)
            salary   = _text_from(card, _SALARY_SELECTORS)

            if not company:
                continue

            print(f"     + {title[:45]!r:47s} @ {company[:28]!r}"
                  + (f"  {salary}" if salary else ""))
            jobs.append({
                "title":    title,
                "company":  company,
                "location": location,
                "salary":   salary,
                "url":      href,
            })
        except Exception as e:
            print(f"     ⚠️  card error: {e}")
            continue

    return jobs


def _collect_cards_from_anchors(page: Page, max_count: int) -> list[dict]:
    """
    Fallback: scan all title anchors and walk the DOM for context.
    Used when no card-level selector matches.
    """
    seen_urls: set[str] = set()
    jobs: list[dict]    = []

    try:
        anchors = page.query_selector_all("a[href*='/job/']")
    except Exception:
        return []

    for anchor in anchors:
        if len(jobs) >= max_count:
            break
        try:
            href = (anchor.get_attribute("href") or "").strip()
            if not href or "/job/" not in href:
                continue
            if href.startswith("/"):
                href = BASE_URL + href
            if href in seen_urls:
                continue

            title = " ".join((anchor.inner_text() or "").split())
            if not title or len(title) < 3:
                continue

            seen_urls.add(href)

            try:
                data     = page.evaluate(_CARD_CONTEXT_JS, anchor)
                company  = (data.get("company")  or "").strip()
                location = (data.get("location") or "").strip()
                salary   = (data.get("salary")   or "").strip()
            except Exception:
                company = location = salary = ""

            if not company:
                continue

            print(f"     + {title[:45]!r:47s} @ {company[:28]!r}"
                  + (f"  {salary}" if salary else ""))
            jobs.append({
                "title":    title,
                "company":  company,
                "location": location,
                "salary":   salary,
                "url":      href,
            })
        except Exception as e:
            print(f"     ⚠️  anchor error: {e}")
            continue

    return jobs


def _collect_cards(page: Page, max_count: int) -> list[dict]:
    """
    Scroll through the page and collect all job cards.

    On the first scroll pass: run the selector probe.
    Each pass: try card-level selectors first, fall back to anchor scan.
    Accumulates across scroll passes — deduplicates by URL.
    """
    all_jobs: dict[str, dict] = {}   # url → job dict (dedup across scrolls)

    for scroll_i in range(MAX_SCROLLS):
        if scroll_i == 0:
            _probe_selectors(page)

        _dismiss_overlays(page)

        # Try card-level selectors first
        batch: list[dict] = []
        for sel in _CARD_SELECTORS[:-1]:   # exclude the broad anchor fallback
            try:
                if page.query_selector(sel):
                    batch = _collect_cards_from_articles(page, sel, max_count)
                    if batch:
                        break
            except Exception:
                continue

        # Fall back to anchor scan if card selectors found nothing
        if not batch:
            batch = _collect_cards_from_anchors(page, max_count)

        print(f"   scroll {scroll_i + 1}/{MAX_SCROLLS}: "
              f"{len(batch)} jobs visible  |  {len(all_jobs)} unique so far")

        for job in batch:
            all_jobs[job["url"]] = job

        if len(all_jobs) >= max_count:
            break

        # Scroll to trigger lazy-loading
        page.evaluate("window.scrollBy(0, 1200)")
        _pause(900, 1800)

    return list(all_jobs.values())


# ── Search navigation ──────────────────────────────────────────────────────────

def _build_url(query: str, city: str = CITY_FILTER) -> str:
    """Build a Built In job search URL for the given query and city."""
    encoded = query.replace(" ", "+")
    return f"{BASE_URL}/jobs?search={encoded}&city={city}"


def _search(page: Page, query: str, city: str = CITY_FILTER) -> bool:
    """
    Navigate to the Built In jobs search page for this query+city.
    Returns False on navigation timeout; True on success.
    """
    url = _build_url(query, city)
    print(f"\n🔎  Built In discover: '{query}'")
    print(f"    → {url}")

    try:
        page.goto(url, wait_until="domcontentloaded", timeout=60_000)
    except Exception as e:
        print(f"   ⚠️  Navigation timeout: {e}")
        return False

    # Wait for job content to hydrate
    for sel in ["article[data-id]", ".job-boundingbox", "a[href*='/job/']", "main"]:
        try:
            page.wait_for_selector(sel, timeout=15_000)
            break
        except Exception:
            pass

    _dismiss_overlays(page)
    _pause(1200, 2000)
    return True


# ── DB save ────────────────────────────────────────────────────────────────────

def _save_new_jobs(new_jobs: list[dict]) -> int:
    """
    Batch-insert jobs that passed the new/known split.
    Returns the number actually saved.
    """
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
                platform      = Platform.builtin,
                url           = job["url"][:2000],
                location      = job.get("location", "")[:255],
                status        = "discovered",
                raw_metadata  = {"salary": job.get("salary", "")},
                first_seen_at = datetime.now(timezone.utc),
                last_seen_at  = datetime.now(timezone.utc),
            ))
            saved += 1
    return saved


# ── Discover loop ──────────────────────────────────────────────────────────────

def discover_builtin(
    page:    Page,
    queries: list[str],
    city:    str = CITY_FILTER,
) -> tuple[int, int]:
    """
    For every search query: navigate → collect cards → save new ones.
    Returns (total_seen, total_new).
    """
    total_seen = 0
    total_new  = 0

    for query in queries:
        if not _search(page, query, city):
            continue

        cards = _collect_cards(page, max_count=MAX_CARDS)
        print(f"   {len(cards)} unique cards collected")

        # Split new vs already-known
        new_jobs: list[dict] = []
        with get_db_context() as db:
            for job in cards:
                ext_id = _make_external_id(job["url"], job["company"], job["title"])
                if not db.query(Job).filter(Job.external_id == ext_id).first():
                    new_jobs.append(job)

        already_known = len(cards) - len(new_jobs)
        print(f"   {len(new_jobs)} new  |  {already_known} already known")

        saved = _save_new_jobs(new_jobs)
        total_seen += len(cards)
        total_new  += saved
        print(f"   ✅ Saved {saved} new jobs")

    return total_seen, total_new


# ── Endpoint-callable entry point ──────────────────────────────────────────────

def discover_for_endpoint(keyword: str, location: str = "New+York") -> int:
    """
    Single-keyword Built In search via Playwright.  Returns count of new jobs saved.
    Called from POST /discover endpoint and GET /discover/stream.

    `location` is passed through but Built In uses city= not a free-text param;
    we keep the signature consistent with other scrapers.
    """
    _ensure_builtin_enum()

    # Map common location strings to Built In's city filter
    city = _resolve_city(location)

    with sync_playwright() as p:
        browser, ctx = _make_context(p)
        page         = ctx.new_page()
        saved        = 0
        try:
            if not _search(page, keyword, city):
                return 0

            cards = _collect_cards(page, max_count=MAX_CARDS)

            new_jobs: list[dict] = []
            with get_db_context() as db:
                for job in cards:
                    ext_id = _make_external_id(job["url"], job["company"], job["title"])
                    if not db.query(Job).filter(Job.external_id == ext_id).first():
                        new_jobs.append(job)

            saved = _save_new_jobs(new_jobs)
        finally:
            browser.close()

    print(f"  [builtin] {saved} new jobs saved (keyword={keyword!r}, city={city!r})")
    return saved


def _resolve_city(location: str) -> str:
    """
    Map a free-text location string to Built In's city= query param value.
    Defaults to New+York if the location can't be mapped.
    """
    loc = location.lower()
    if any(w in loc for w in ("york", "nyc", "new york")):
        return "New+York"
    if "san francisco" in loc or "sf" in loc or "bay area" in loc:
        return "San+Francisco"
    if "los angeles" in loc or " la" in loc:
        return "Los+Angeles"
    if "boston" in loc:
        return "Boston"
    if "chicago" in loc:
        return "Chicago"
    if "seattle" in loc:
        return "Seattle"
    if "austin" in loc:
        return "Austin"
    if "denver" in loc:
        return "Denver"
    if "remote" in loc:
        return "Remote"
    # Default: NYC (where we started)
    return "New+York"


# ── Entry point ────────────────────────────────────────────────────────────────

def run() -> None:
    _ensure_builtin_enum()

    # Load candidate's search_queries from DB
    with get_db_context() as db:
        candidate = db.query(Candidate).filter(Candidate.id == CANDIDATE_ID).first()
        if not candidate:
            print(f"❌ Candidate {CANDIDATE_ID} not found. Run setup_candidate.py first.")
            return
        queries: list[str] = candidate.search_queries or []
        print(f"👤  {candidate.first_name} {candidate.last_name}")
        print(f"🔍  {len(queries)} search queries: {queries}\n")

    if not queries:
        print("⚠️  No search_queries on this candidate profile.")
        return

    with sync_playwright() as p:
        browser, ctx = _make_context(p)
        page         = ctx.new_page()
        try:
            total_seen, total_new = discover_builtin(page, queries)
        finally:
            browser.close()

    print()
    print("━" * 52)
    print(f"Built In Discovery  👁 {total_seen} seen  ✅ {total_new} new saved")
    print("━" * 52)


if __name__ == "__main__":
    run()
