"""
scraper_wellfound.py — Wellfound (AngelList) job discovery via Playwright.

Searches wellfound.com/jobs for each configured query, scrolls to load cards,
extracts title / company / location / url, and saves every new job to the jobs
table with platform="wellfound", status="discovered".  No application is ever
submitted — pure discovery, same pattern as test_linkedin.py's discover mode.

Run:
    python scraper_wellfound.py

Wellfound is public (no login required to browse), but shows a signup prompt
after ~20 cards.  The scraper dismisses known overlay patterns automatically
and keeps collecting whatever is visible before the wall appears.
"""

import hashlib
import random
import re
import sys
from datetime import datetime, timezone

from dotenv import load_dotenv
from playwright.sync_api import sync_playwright, Page

load_dotenv()

from database.db import get_db_context, engine   # noqa: E402 (after load_dotenv)
from database.models import Job, Platform          # noqa: E402
from sqlalchemy import text                        # noqa: E402

# ── Config ────────────────────────────────────────────────────────────────────

SEARCH_QUERIES = [
    "software engineer intern",
    "SDET intern",
]

BASE_URL    = "https://wellfound.com"
MAX_SCROLLS = 10        # scroll passes per query
MAX_CARDS   = 200       # hard cap per query


# ── Schema guard ──────────────────────────────────────────────────────────────

def _ensure_wellfound_enum() -> None:
    """Add 'wellfound' to the PostgreSQL platform enum if missing. Idempotent."""
    try:
        with engine.connect().execution_options(
            isolation_level="AUTOCOMMIT"
        ) as conn:
            conn.execute(
                text("ALTER TYPE platform ADD VALUE IF NOT EXISTS 'wellfound'")
            )
    except Exception:
        pass   # value already present or non-PostgreSQL environment


# ── Browser factory ───────────────────────────────────────────────────────────

def _make_context(playwright):
    """Launch Chromium with human-like settings (matches LinkedIn scraper)."""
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


# ── Human-like helpers ────────────────────────────────────────────────────────

def _pause(min_ms: int = 800, max_ms: int = 2000) -> None:
    import time
    time.sleep(random.uniform(min_ms / 1000, max_ms / 1000))


def _dismiss_overlays(page: Page) -> None:
    """
    Dismiss cookie banners, sign-up prompts, and other modal overlays that
    Wellfound shows to unauthenticated visitors.  Each selector is tried once;
    if the element exists and is visible it is clicked and we stop.
    """
    candidates = [
        # Cookie / GDPR banners
        "button:has-text('Accept all')",
        "button:has-text('Accept')",
        # Sign-up / join modals
        "button:has-text('No thanks')",
        "button:has-text('Continue browsing')",
        "button:has-text('Skip')",
        # Generic close buttons
        "button[aria-label='Close']",
        "button[aria-label='Dismiss']",
        "[class*='modal'] button[class*='close']",
        "[class*='Modal'] button[class*='close']",
        # Wellfound-specific overlay close
        "[data-test='CloseButton']",
        "button:has-text('×')",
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


# ── External ID ───────────────────────────────────────────────────────────────

def _make_external_id(url: str, company: str, title: str) -> str:
    """
    Prefer the numeric Wellfound job ID embedded in the URL slug:
        /jobs/3068247-software-engineer-intern  →  wellfound_3068247

    Falls back to a short MD5 of company+title when the URL has no numeric ID.
    """
    m = re.search(r"/jobs/(\d+)", url)
    if m:
        return f"wellfound_{m.group(1)}"
    key = f"wellfound::{company.lower().strip()}::{title.lower().strip()}"
    return "wellfound_" + hashlib.md5(key.encode()).hexdigest()[:20]


# ── Selector probe ────────────────────────────────────────────────────────────

#  Wellfound uses React + CSS Modules whose generated class names change on
#  every deploy.  The most stable handles are:
#    • href attributes on anchor tags (structural, not presentational)
#    • data-test attributes (authored for testing, change rarely)
#    • ARIA roles
#
#  Job anchors:  <a href="/jobs/NNNN-slug">Title</a>
#  Company anchors: <a href="/company/slug">Company</a>
#
#  Strategy: collect every <a href*="/jobs/"> on the page, then for each
#  anchor walk up the DOM (via JS evaluate) to find the nearest company
#  link and location text in the same card container.

_CARD_SELECTORS = [
    # Prefer data-test attrs — most stable
    "[data-test='StartupResult']",
    "[data-test='JobListing']",
    "[data-test='JobSearchResult']",
    # Class-name fragments that Wellfound has used historically
    "[class*='StartupResult']",
    "[class*='JobSearchResult']",
    "[class*='jobListing']",
    # Broad fallback: any element containing a /jobs/ link
    # (used only for the probe counter; actual extraction uses anchor scan)
    "a[href*='/jobs/']",
]


def _probe_selectors(page: Page) -> None:
    """Print how many elements each card selector finds (debug probe)."""
    print("   selector probe:")
    for sel in _CARD_SELECTORS:
        try:
            n = len(page.query_selector_all(sel))
            print(f"     {sel!r:55s} → {n}")
        except Exception as e:
            print(f"     {sel!r:55s} → error: {e}")


# ── Card data extraction ──────────────────────────────────────────────────────

_CARD_CONTEXT_JS = """
el => {
    /*
     * Walk up at most 10 parent elements from the job <a> anchor.
     * At each level check whether the subtree contains a company link
     * (/company/ href).  When found, extract:
     *   company  — the link's visible text
     *   location — first short span/p whose text looks like a place name
     *              (contains a comma, "Remote", or ends with a 2-letter state code)
     */
    let node = el.parentElement;
    for (let i = 0; i < 10; i++) {
        if (!node) break;

        const compLink = node.querySelector('a[href*="/company/"]');
        if (!compLink) { node = node.parentElement; continue; }

        const company = compLink.innerText.trim();

        // Location heuristic: walk all short text nodes in the card
        const locEl = Array.from(
            node.querySelectorAll('span, p, div')
        ).find(s => {
            const t = (s.innerText || '').trim();
            if (!t || t.length < 2 || t.length > 90) return false;
            // Skip if it looks like a salary, years-exp, or job-type label
            if (/\$|yr|year|full.time|part.time|contract/i.test(t)) return false;
            // Accept if it mentions Remote or looks like "City, State"
            return /remote/i.test(t) || /,/.test(t) || /\b[A-Z]{2}\b/.test(t);
        });
        const location = locEl ? locEl.innerText.trim() : '';

        return { company, location };
    }
    return { company: '', location: '' };
}
"""


def _collect_cards(page: Page, max_count: int) -> list[dict]:
    """
    Scroll through the page and collect job cards.

    Phase 1 (first scroll pass): run the selector probe for debug output.
    Each subsequent pass: scan all visible <a href*="/jobs/"> anchors and
    extract title / company / location / url via JS evaluate.

    Returns a deduplicated list of dicts.
    """
    seen_urls: set[str] = set()
    jobs: list[dict]    = []

    for scroll_i in range(MAX_SCROLLS):

        # ── Selector probe on first pass ─────────────────────────────────────
        if scroll_i == 0:
            _probe_selectors(page)

        _dismiss_overlays(page)

        # ── Collect all job anchor elements ───────────────────────────────────
        try:
            anchors = page.query_selector_all("a[href*='/jobs/']")
        except Exception:
            anchors = []

        print(f"   scroll {scroll_i + 1}/{MAX_SCROLLS}: "
              f"{len(anchors)} job anchors visible")

        for anchor in anchors:
            try:
                href = (anchor.get_attribute("href") or "").strip()
                if not href or "/jobs/" not in href:
                    continue
                # Make absolute
                if href.startswith("/"):
                    href = BASE_URL + href

                if href in seen_urls:
                    continue

                # Must have meaningful visible text — logo-only links have none
                title = (anchor.inner_text() or "").strip()
                # Strip internal newlines / extra spaces
                title = " ".join(title.split())
                if not title or len(title) < 3:
                    continue

                seen_urls.add(href)

                # ── Company + location via DOM walk ───────────────────────────
                try:
                    data     = page.evaluate(_CARD_CONTEXT_JS, anchor)
                    company  = (data.get("company")  or "").strip()
                    location = (data.get("location") or "").strip()
                except Exception:
                    company  = ""
                    location = ""

                if not company:
                    continue    # can't attribute the job — skip

                print(f"     + {title[:45]!r:47s} @ {company[:28]!r}")
                jobs.append({
                    "title":    title,
                    "company":  company,
                    "location": location,
                    "url":      href,
                })

                if len(jobs) >= max_count:
                    return jobs

            except Exception as e:
                print(f"     ⚠️  anchor error: {e}")
                continue

        # ── Scroll down to trigger lazy loading ───────────────────────────────
        page.evaluate("window.scrollBy(0, 1000)")
        _pause(900, 1800)

    return jobs


# ── Search navigation ─────────────────────────────────────────────────────────

def _search(page: Page, query: str) -> bool:
    """
    Navigate to wellfound.com/jobs?q=<query>.
    Returns False if navigation times out; True otherwise.

    Waits for at least one job anchor to appear (up to 15 s) so we know
    the React hydration has completed before we start scraping.
    """
    encoded = query.replace(" ", "+")
    url     = f"{BASE_URL}/jobs?q={encoded}"
    print(f"\n🔎  Wellfound discover: '{query}'")
    print(f"    → {url}")

    try:
        page.goto(url, wait_until="domcontentloaded", timeout=60_000)
    except Exception as e:
        print(f"   ⚠️  Navigation timeout: {e}")
        return False

    # Wait for at least one job link (React hydration can take a few seconds)
    for sel in ["a[href*='/jobs/']", "[class*='results']", "main"]:
        try:
            page.wait_for_selector(sel, timeout=15_000)
            break
        except Exception:
            pass

    _dismiss_overlays(page)
    _pause(1500, 2500)
    return True


# ── DB save (insert-if-not-exists) ────────────────────────────────────────────

def _save_new_jobs(new_jobs: list[dict]) -> int:
    """
    Batch-insert jobs that passed the Phase-1 new/known split.
    A final guard query inside the transaction catches any concurrent-run dupes.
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
                platform      = Platform.wellfound,
                url           = job["url"][:2000],
                location      = job["location"][:255],
                status        = "discovered",
                first_seen_at = datetime.now(timezone.utc),
                last_seen_at  = datetime.now(timezone.utc),
            ))
            saved += 1
    return saved


# ── Discover loop (mirrors discover_linkedin) ─────────────────────────────────

def discover_wellfound(page: Page, keyword: str) -> tuple[int, int]:
    """
    Search Wellfound for `keyword`, collect cards, and save new ones.
    Returns (total_seen, total_new).
    """
    total_seen = 0
    total_new  = 0

    for query in [keyword]:
        if not _search(page, query):
            continue

        cards = _collect_cards(page, max_count=MAX_CARDS)
        print(f"   {len(cards)} unique cards collected")

        # ── Phase 1: split new vs already-known ──────────────────────────────
        new_jobs: list[dict] = []
        with get_db_context() as db:
            for job in cards:
                ext_id = _make_external_id(job["url"], job["company"], job["title"])
                if db.query(Job).filter(Job.external_id == ext_id).first():
                    pass   # known — skip, never overwrite
                else:
                    new_jobs.append(job)

        already_known = len(cards) - len(new_jobs)
        print(f"   {len(new_jobs)} new  |  {already_known} already known")

        # ── Phase 2: batch-save new jobs ─────────────────────────────────────
        saved = _save_new_jobs(new_jobs)

        total_seen += len(cards)
        total_new  += saved
        print(f"   ✅ Saved {saved} new jobs")

    return total_seen, total_new


# ── Endpoint-callable entry point ─────────────────────────────────────────────

def discover_for_endpoint(keyword: str, location: str = "United States") -> int:
    """
    Single-keyword Wellfound search via Playwright.  Returns count of new jobs saved.
    Called from POST /discover endpoint.
    """
    _ensure_wellfound_enum()

    with sync_playwright() as p:
        browser, ctx = _make_context(p)
        page         = ctx.new_page()
        try:
            if not _search(page, keyword):
                return 0

            cards = _collect_cards(page, max_count=MAX_CARDS)

            # Phase 1: split new vs already-known
            new_jobs: list[dict] = []
            with get_db_context() as db:
                for job in cards:
                    ext_id = _make_external_id(job["url"], job["company"], job["title"])
                    if not db.query(Job).filter(Job.external_id == ext_id).first():
                        new_jobs.append(job)

            saved = _save_new_jobs(new_jobs)
        finally:
            browser.close()

    print(f"  [wellfound] {saved} new jobs saved (keyword={keyword!r})")
    return saved


# ── Entry point ───────────────────────────────────────────────────────────────

def run() -> None:
    _ensure_wellfound_enum()

    # Keyword from CLI arg, e.g.:  python scraper_wellfound.py "data engineer intern"
    keyword = sys.argv[1] if len(sys.argv) > 1 else SEARCH_QUERIES[0]

    with sync_playwright() as p:
        browser, ctx = _make_context(p)
        page         = ctx.new_page()

        try:
            total_seen, total_new = discover_wellfound(page, keyword)
        finally:
            browser.close()

    print()
    print("━" * 52)
    print(f"Wellfound Discovery  keyword={keyword!r}")
    print(f"  👁 {total_seen} seen  ✅ {total_new} new saved")
    print("━" * 52)


if __name__ == "__main__":
    run()
