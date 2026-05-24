"""
test_linkedin.py — LinkedIn job discovery and Easy Apply automation.

Modes (set LINKEDIN_MODE env var or profile["linkedin_mode"]):
  discover  — scroll job listings, save title/company/location/url to the
              jobs table as status="discovered", never click Apply  [default]
  apply     — full Easy Apply pipeline, honours submit_applications flag

Run:
  python -m pytest test_linkedin.py -v -s                   # discover (default)
  LINKEDIN_MODE=apply python -m pytest test_linkedin.py -v -s  # apply
"""

import re
from datetime import datetime, timezone

import pytest
from playwright.sync_api import Page, sync_playwright

from conftest import (
    PROFILE, human_pause, slow_type, slow_fill,
    passes_filters, api_record, api_check_duplicate,
)
from ai_services import enrich_and_score_job
from database.db import get_db_context
from database.models import Job, Platform
from elements import (
    linkedin_find_easy_apply_button,
    linkedin_find_submit_button,
    linkedin_find_cover_letter_field,
    linkedin_find_form_field,
    linkedin_find_file_upload,
    linkedin_find_job_description,
    linkedin_find_dismiss_button,
    find_radio_yes,
    find_empty_number_inputs,
)


# ── Shared helpers ──────────────────────────────────────────────────────────

def login_linkedin(page: Page, profile: dict):
    page.goto("https://www.linkedin.com/login", wait_until="networkidle")
    if profile["linkedin_email"] and profile["linkedin_password"]:
        slow_type(page, "#username", profile["linkedin_email"])
        slow_type(page, "#password", profile["linkedin_password"])
        page.click('[data-litms-control-urn="login-submit"]')
        page.wait_for_url("**/feed/**", timeout=20_000)
        print("✅ LinkedIn: logged in")
    else:
        import sys
        if not sys.stdin.isatty():
            raise RuntimeError(
                "LINKEDIN_EMAIL / LINKEDIN_PASSWORD not set and stdin is not a TTY "
                "(running inside FastAPI or a background worker). "
                "Set credentials in .env to enable headless login."
            )
        print("\n⚠️  Log into LinkedIn manually, press ENTER when ready.")
        input("   ENTER > ")


def search_linkedin(page: Page, query: str, profile: dict) -> bool:
    """
    Navigate to LinkedIn job search.
    Returns False if navigation times out.
    After loading, waits for job cards to render and saves a debug screenshot.
    """
    q   = query.replace(" ", "%20")
    loc = profile.get("location", "").replace(" ", "%20")
    try:
        page.goto(
            f"https://www.linkedin.com/jobs/search/?keywords={q}&location={loc}"
            f"&f_AL=true&f_JT=I&sortBy=DD",
            wait_until="domcontentloaded",
            timeout=60_000,
        )
    except Exception as e:
        print(f"   ⚠️  Navigation timeout for '{query}': {e}")
        return False

    # Give JS-rendered cards time to appear (LinkedIn hydrates after DOM load)
    try:
        page.wait_for_selector(
            ", ".join(_CARD_SELECTORS),
            timeout=15_000,
        )
    except Exception:
        pass  # 0-card result will surface in collect_cards

    # Debug screenshot so we can see exactly what the page looks like
    try:
        safe_q = re.sub(r"[^\w]", "_", query)[:40]
        path   = f"linkedin_search_{safe_q}.png"
        page.screenshot(path=path, full_page=False)
        print(f"   📸 screenshot → {path}")
    except Exception:
        pass

    human_pause(1500, 3000)
    return True


# ── Selector fallback chains ─────────────────────────────────────────────────
# Tried in order; first selector that returns > 0 elements wins.
# LinkedIn rewrites class names frequently — the data-* attribute selectors
# are the most stable since they're semantic rather than presentational.

_CARD_SELECTORS = [
    "li[data-occludable-job-id]",          # classic list items with job id attr
    "div[data-job-id]",                    # newer card wrapper
    ".job-card-container",                 # common card class
    ".jobs-search-results__list-item",     # search result list items
    ".scaffold-layout__list-item",         # generic layout list items
]

_COMPANY_SELECTORS = [
    ".job-card-container__primary-description",
    ".artdeco-entity-lockup__subtitle",
    ".job-card-container__company-name",
    ".job-card-container__company",
]

_LOCATION_SELECTORS = [
    ".job-card-container__metadata-item",
    ".artdeco-entity-lockup__caption",
    ".job-card-container__metadata-wrapper",
]


def _first_text(card, selectors: list[str]) -> str:
    """Return inner_text of the first selector that matches, or ''."""
    for sel in selectors:
        try:
            el = card.query_selector(sel)
            if el:
                t = el.inner_text().strip()
                if t:
                    return t
        except Exception:
            pass
    return ""


def _parse_card(card) -> dict | None:
    """
    Extract all fields from one job card element.

    Anchors everything to the title <a> element:
      - href  → canonical job URL + job ID (most reliable source)
      - aria-label attribute → clean title (no duplication, no "with verification")
      - inner_text fallback  → first line only (strip LinkedIn's appended text)

    Returns None if no job ID can be found (card is a non-job list item).
    """
    # ── Find the title anchor ─────────────────────────────────────────────
    title_a = (
        card.query_selector("a.job-card-list__title")
        or card.query_selector("a[href*='/jobs/view/']")
    )

    # ── URL + Job ID from the anchor href ─────────────────────────────────
    url = ""
    jid = (
        card.get_attribute("data-occludable-job-id")
        or card.get_attribute("data-job-id")
    )
    if title_a:
        href = title_a.get_attribute("href") or ""
        m = re.search(r"/jobs/view/(\d+)", href)
        if m:
            jid = jid or m.group(1)           # prefer data-attribute, fall back to href
            url = f"https://www.linkedin.com/jobs/view/{m.group(1)}/"

    if not jid:
        return None
    jid = str(jid).strip()

    if not url and jid.isdigit():
        url = f"https://www.linkedin.com/jobs/view/{jid}/"

    # ── Title: aria-label attribute is cleanest (no duplication) ─────────
    title = ""
    if title_a:
        # aria-label="Software Eng Intern at Acme (opens in a new tab)" — strip suffix
        title = (title_a.get_attribute("aria-label") or "").strip()
        title = re.sub(r"\s*\(opens?\s+in\s+a\s+new\s+tab\)\s*$", "", title,
                       flags=re.I).strip()
        if not title:
            # inner_text may contain the title twice with a newline — take first line only
            title = (title_a.inner_text() or "").split("\n")[0].strip()

    if not title:
        title = _first_text(card, [
            ".artdeco-entity-lockup__title",
            ".job-card-list__title--link",
            "strong",
            "h3",
        ])

    # ── Company + Location ────────────────────────────────────────────────
    company = _first_text(card, _COMPANY_SELECTORS)
    loc     = _first_text(card, _LOCATION_SELECTORS)

    return {
        "id":       jid,
        "title":    title   or "Unknown",
        "company":  company or "Unknown",
        "location": loc,
        "url":      url,
    }


def collect_cards(page: Page, max_count: int) -> list[dict]:
    """
    Scroll through job listing cards and return a list of dicts with:
      id, title, company, location, url, card (Playwright handle)

    Probes every selector in _CARD_SELECTORS on the first scroll pass and
    prints the count each finds, so we can see which one is live on the
    current LinkedIn markup.

    Never skips a card that has a job ID — title and company fall back to
    safe defaults rather than causing the card to be dropped.
    """
    jobs, seen = [], set()

    for scroll_i in range(8):
        # On the very first pass, probe and log every candidate selector
        if scroll_i == 0:
            print("   selector probe:")
            for sel in _CARD_SELECTORS:
                try:
                    n = len(page.query_selector_all(sel))
                    print(f"     {sel!r:55s} → {n}")
                except Exception as e:
                    print(f"     {sel!r:55s} → error: {e}")

        # Pick the first selector that returns any elements
        raw_cards: list = []
        for sel in _CARD_SELECTORS:
            try:
                raw_cards = page.query_selector_all(sel)
                if raw_cards:
                    break
            except Exception:
                pass

        for i, card in enumerate(raw_cards, 1):
            try:
                # ── Job ID ───────────────────────────────────────────────
                jid = (
                    card.get_attribute("data-occludable-job-id")
                    or card.get_attribute("data-job-id")
                )
                if not jid:
                    # Last resort: parse job ID from any /jobs/view/ href
                    try:
                        a = card.query_selector("a[href*='/jobs/view/']")
                        if a:
                            href = a.get_attribute("href") or ""
                            m = re.search(r"/jobs/view/(\d+)", href)
                            if m:
                                jid = m.group(1)
                    except Exception:
                        pass
                if not jid:
                    continue                     # truly no ID — not a job card
                jid = str(jid).strip()
                if jid in seen:
                    continue
                seen.add(jid)

                # ── Title — try four sources, never fail ─────────────────
                title = ""
                # a) aria-label on any anchor (cleanest, no duplication)
                if not title:
                    try:
                        a = card.query_selector("a[aria-label]")
                        if a:
                            t = (a.get_attribute("aria-label") or "").strip()
                            t = re.sub(
                                r"\s*\(opens?\s+in\s+a\s+new\s+tab\)\s*$",
                                "", t, flags=re.I,
                            ).strip()
                            title = t
                    except Exception:
                        pass
                # b) dedicated title-link class
                if not title:
                    try:
                        el = card.query_selector(".job-card-list__title--link")
                        if el:
                            title = el.inner_text().split("\n")[0].strip()
                    except Exception:
                        pass
                # c) any <strong>
                if not title:
                    try:
                        el = card.query_selector("strong")
                        if el:
                            title = el.inner_text().strip()
                    except Exception:
                        pass
                # d) safe fallback — do not skip the card
                if not title:
                    title = "Unknown"

                # ── Company — two selectors, None fallback ───────────────
                company = ""
                if not company:
                    try:
                        el = card.query_selector(".artdeco-entity-lockup__subtitle")
                        if el:
                            company = el.inner_text().strip()
                    except Exception:
                        pass
                if not company:
                    try:
                        el = card.query_selector('span[class*="subtitle"]')
                        if el:
                            company = el.inner_text().strip()
                    except Exception:
                        pass

                # ── Location ─────────────────────────────────────────────
                loc = _first_text(card, _LOCATION_SELECTORS)

                # ── URL — always constructable from a numeric job ID ──────
                url = (
                    f"https://www.linkedin.com/jobs/view/{jid}/"
                    if jid.isdigit() else ""
                )

                print(
                    f"  [{i}] id={jid}  "
                    f"title={title!r}  "
                    f"company={company!r}"
                )

                jobs.append({
                    "id":       jid,
                    "title":    title,
                    "company":  company or "Unknown",
                    "location": loc,
                    "url":      url,
                    "card":     card,
                })
                if len(jobs) >= max_count:
                    return jobs

            except Exception as e:
                print(f"  [{i}] ⚠️  card error: {e}")
                continue

        page.evaluate("window.scrollBy(0, 900)")
        human_pause(800, 1600)

    return jobs


# ── Discovery mode ──────────────────────────────────────────────────────────

def _fetch_jd_for_card(page: Page, job: dict) -> str:
    """
    Click a job card to load its detail panel, then extract and return
    the full description text.  Mirrors the per-card click used in
    apply_linkedin — the right-side panel updates without navigating away,
    so all remaining card handles stay valid.
    Returns "" on any failure (job is still saved, just without a description).
    """
    try:
        job["card"].click()
        human_pause(1200, 2000)
        return linkedin_find_job_description(page)
    except Exception as e:
        print(f"   ⚠️  JD fetch failed for '{job.get('title', '?')}': {e}")
        return ""


def discover_linkedin(
    page: Page,
    profile: dict,
    keyword: str,
    location: str = "United States",
) -> tuple[int, int]:
    """
    Search LinkedIn for `keyword` in `location`, scroll job listings, and save
    each new job to the jobs table with status="discovered".  Never clicks Apply.

    For new jobs (not already in DB):
      1. Clicks each card to load the full description from the detail panel.
      2. Calls enrich_and_score_job() to score the match against the candidate
         profile and extract JD skills.
      3. Saves title / company / location / url / description / match_score.

    Already-known jobs just get last_seen_at bumped.

    Returns (total_seen, total_new).
    """
    # Inject location into profile so search_linkedin can read it
    profile    = {**profile, "location": location}
    queries    = [keyword]
    total_seen = total_new = 0

    for query in queries:
        print(f"\n🔎 LinkedIn discover: '{query}'")
        if not search_linkedin(page, query, profile):
            continue

        jobs = collect_cards(page, max_count=200)
        print(f"   Found {len(jobs)} cards")

        # ── Phase 1: separate new from already-known ──────────────────────
        new_jobs: list[dict] = []
        with get_db_context() as db:
            for job in jobs:
                jid      = str(job["id"])
                existing = db.query(Job).filter(Job.external_id == jid).first()
                if not existing:
                    new_jobs.append(job)  # skip existing — never overwrite

        print(f"   {len(new_jobs)} new  |  {len(jobs) - len(new_jobs)} already known")

        if not new_jobs:
            total_seen += len(jobs)
            continue

        # ── Phase 2: click each new card, fetch description, score ────────
        enriched: list[dict] = []
        for i, job in enumerate(new_jobs, 1):
            jd = _fetch_jd_for_card(page, job)

            if jd:
                result = enrich_and_score_job(
                    job["title"], job["company"], jd, profile
                )
                score = result["score"]
                print(
                    f"   [{i}/{len(new_jobs)}] 🎯 {job['title'][:42]}"
                    f" @ {job['company'][:22]}  score={score}"
                )
            else:
                score = None
                print(
                    f"   [{i}/{len(new_jobs)}] ⚠️  no JD — "
                    f"{job['title'][:42]} @ {job['company'][:22]}"
                )

            enriched.append({
                "id":          str(job["id"]),
                "title":       job["title"],
                "company":     job["company"],
                "location":    job.get("location", ""),
                "url":         job.get("url", ""),
                "description": jd,
                "match_score": score,
            })

        # ── Phase 3: batch-save all new jobs ──────────────────────────────
        saved = 0
        with get_db_context() as db:
            for job in enriched:
                # Guard against a concurrent run saving the same job
                if db.query(Job).filter(Job.external_id == job["id"]).first():
                    continue
                db.add(Job(
                    external_id   = job["id"],
                    title         = job["title"][:500],
                    company       = job["company"][:500],
                    platform      = Platform.linkedin,
                    url           = job["url"],
                    location      = (job["location"] or "")[:255],
                    description   = job["description"] or None,
                    match_score   = job["match_score"],
                    status        = "discovered",
                    first_seen_at = datetime.utcnow(),
                    last_seen_at  = datetime.utcnow(),
                ))
                saved += 1

        total_new  += saved
        total_seen += len(jobs)
        print(f"   ✅ Saved {saved} new jobs with descriptions + scores")

    return total_seen, total_new


# ── Endpoint-callable entry point ─────────────────────────────────────────────

def discover_for_endpoint(keyword: str, location: str = "United States") -> int:
    """
    Single-keyword LinkedIn discover via Playwright.  Returns count of new jobs saved.
    Called from POST /discover endpoint.
    """
    profile = {**PROFILE, "location": location}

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
            login_linkedin(page, profile)
            _, total_new = discover_linkedin(page, profile, keyword, location)
        finally:
            browser.close()

    print(f"  [linkedin] {total_new} new jobs saved (keyword={keyword!r})")
    return total_new


# ── Apply mode ──────────────────────────────────────────────────────────────

def fill_easy_apply(page: Page, company: str, role: str, cl: str, profile: dict) -> bool:
    api_key = profile.get("anthropic_api_key", "")

    for step in range(12):
        human_pause(700, 1400)

        # ── Contact info ──────────────────────────────────────────────────
        for label, val in [
            ("First name",          profile["first_name"]),
            ("Last name",           profile["last_name"]),
            ("Email address",       profile["email"]),
            ("Phone",               profile["phone"]),
            ("Mobile phone number", profile["phone"]),
            ("LinkedIn Profile",    profile.get("linkedin_url", "")),
        ]:
            if not val:
                continue
            try:
                field = linkedin_find_form_field(page, label, api_key)
                if field and not field.input_value():
                    slow_fill(field, val)
            except Exception:
                pass

        # ── Resume ────────────────────────────────────────────────────────
        try:
            upload = linkedin_find_file_upload(page)
            if upload:
                upload.set_input_files(profile["resume_path"])
        except Exception:
            pass

        # ── Cover letter ──────────────────────────────────────────────────
        try:
            cl_field = linkedin_find_cover_letter_field(page, api_key)
            if cl_field and not cl_field.input_value():
                cl_field.fill(cl)
                print("   📄 Cover letter inserted")
        except Exception:
            pass

        # ── Yes/No radios ─────────────────────────────────────────────────
        for radio in find_radio_yes(page):
            try:
                radio.click()
                human_pause(150, 400)
            except Exception:
                pass

        # ── Empty numeric inputs ──────────────────────────────────────────
        for ni in find_empty_number_inputs(page):
            try:
                ni.fill("0")
            except Exception:
                pass

        # ── Advance ───────────────────────────────────────────────────────
        kind, btn = linkedin_find_submit_button(page, api_key)

        if kind == "submit":
            if profile["submit_applications"]:
                btn.click()
                print(f"   ✅ SUBMITTED → {company}")
            else:
                print(f"   🔍 DRY RUN → {company} (submit_applications=False)")
                dismiss = linkedin_find_dismiss_button(page)
                if dismiss:
                    dismiss.click()
                else:
                    page.keyboard.press("Escape")
            return True

        if kind in ("review", "next"):
            btn.click()
            continue

        # Nothing found — stuck
        print(f"   ⚠️  Stuck at step {step + 1} for {company}")
        page.keyboard.press("Escape")
        return False

    return False


def apply_linkedin(page: Page, profile: dict):
    """Full Easy Apply pipeline — scores, filters, and applies to jobs."""
    queries = profile.get("search_queries", ["internship"])
    target  = profile["max_applications_per_platform"]
    applied = skipped = filtered = dupes = discovered = 0

    for query in queries:
        if applied >= target:
            break
        print(f"\n🔎 LinkedIn: '{query}'")
        if not search_linkedin(page, query, profile):
            continue
        jobs = collect_cards(page, max_count=target * 2)
        print(f"   Found {len(jobs)} cards")

        for job in jobs:
            if applied >= target:
                break
            title, company, jid = job["title"], job["company"], job["id"]

            if api_check_duplicate(profile, title, company, "linkedin"):
                print(f"⏭  Dupe: {title} @ {company}")
                dupes += 1
                continue

            print(f"\n▶  {title} @ {company}")

            try:
                job["card"].click()
                human_pause(1500, 2500)

                jd = linkedin_find_job_description(page)

                ok, reason = passes_filters(f"{title} {jd}", profile)
                if not ok:
                    print(f"   🚫 {reason}")
                    api_record(profile, {
                        "candidate_id": profile["candidate_id"],
                        "title": title, "company": company, "platform": "linkedin",
                        "status": "blocked", "skip_reason": reason,
                        "external_job_id": jid,
                    })
                    filtered += 1
                    continue

                enriched = enrich_and_score_job(title, company, jd, profile)
                score    = enriched["score"]

                if score < profile["min_match_score"]:
                    print(f"   🚫 Score too low (min {profile['min_match_score']})")
                    api_record(profile, {
                        "candidate_id": profile["candidate_id"],
                        "title": title, "company": company, "platform": "linkedin",
                        "status": "low_score", "match_score": score,
                        "external_job_id": jid,
                        "skip_reason": f"score {score} < {profile['min_match_score']}",
                        "raw_metadata": {
                            "score_method": enriched["score_method"],
                            "jd_skills":    enriched["jd_skills"],
                            "skill_gap":    enriched["skill_gap"],
                        },
                    })
                    skipped += 1
                    continue

                apply_btn = linkedin_find_easy_apply_button(
                    page, profile.get("anthropic_api_key", "")
                )
                if not apply_btn:
                    print("   ↩  No Easy Apply — saving as discovered for manual apply")
                    ext_url = page.url
                    with get_db_context() as db:
                        existing = db.query(Job).filter(
                            Job.external_id == str(jid)
                        ).first()
                        if existing:
                            existing.last_seen_at = datetime.utcnow()
                        else:
                            db.add(Job(
                                external_id   = str(jid),
                                title         = title[:500],
                                company       = company[:500],
                                platform      = Platform.linkedin,
                                url           = ext_url,
                                location      = job.get("location", "")[:255],
                                description   = jd,
                                match_score   = score,
                                is_easy_apply = False,
                                is_external   = True,
                                status        = "discovered",
                                first_seen_at = datetime.utcnow(),
                                last_seen_at  = datetime.utcnow(),
                            ))
                    discovered += 1
                    continue

                apply_btn.click()
                human_pause(1000, 2000)

                cl      = enriched["cover_letter"]
                success = fill_easy_apply(page, company, title, cl, profile)
                status  = "applied" if success else "error"

                api_record(profile, {
                    "candidate_id":      profile["candidate_id"],
                    "title":             title,
                    "company":           company,
                    "platform":          "linkedin",
                    "status":            status,
                    "match_score":       score,
                    "description":       jd,
                    "url":               page.url,
                    "cover_letter_body": cl if success else None,
                    "ai_generated":      enriched["cl_provider"] != "template",
                    "is_easy_apply":     True,
                    "external_job_id":   jid,
                    "raw_metadata": {
                        "score_method":  enriched["score_method"],
                        "cl_provider":   enriched["cl_provider"],
                        "jd_skills":     enriched["jd_skills"],
                        "skill_gap":     enriched["skill_gap"],
                        "company_intel": bool(enriched["company_intel"]),
                    },
                })

                if success:
                    applied += 1
                else:
                    skipped += 1

                human_pause(2500, 5000)

            except Exception as e:
                print(f"   ❌ Error: {e}")
                api_record(profile, {
                    "candidate_id": profile["candidate_id"],
                    "title": title, "company": company, "platform": "linkedin",
                    "status": "error", "skip_reason": str(e),
                })
                skipped += 1
                try:
                    page.keyboard.press("Escape")
                    human_pause(1000, 2000)
                except Exception:
                    pass

    print(f"\n{'━'*55}")
    print(f"LinkedIn  ✅ {applied}  👁 {discovered} discovered  ⏭ {skipped}  🚫 {filtered}  🔄 {dupes}")
    print(f"{'━'*55}")


# ── Fixtures ────────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def linkedin_page(browser_context):
    page = browser_context.new_page()
    yield page
    page.close()


# ── Tests ────────────────────────────────────────────────────────────────────

def test_linkedin_login(linkedin_page, profile):
    login_linkedin(linkedin_page, profile)
    assert "linkedin.com" in linkedin_page.url


def test_linkedin_easy_apply(linkedin_page, profile):
    mode = profile.get("linkedin_mode", "discover")

    if mode == "discover":
        keyword  = (profile.get("search_queries") or ["software engineer intern"])[0]
        location = profile.get("location", "United States")
        total_seen, total_new = discover_linkedin(linkedin_page, profile, keyword, location)
        print(f"\n{'━'*55}")
        print(f"LinkedIn Discovery  👁 {total_seen} seen  ✅ {total_new} new saved")
        print(f"{'━'*55}")
    else:
        apply_linkedin(linkedin_page, profile)
