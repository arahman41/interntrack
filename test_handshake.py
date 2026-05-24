"""
test_handshake.py — Handshake native apply using elements.py for resilient selectors.
Run: python -m pytest test_handshake.py -v -s
"""

import hashlib
from datetime import datetime, timezone

import pytest
from playwright.sync_api import Page, sync_playwright
from conftest import (
    PROFILE, human_pause, slow_type, slow_fill,
    passes_filters, api_record, api_check_duplicate,
)
from ai_services import enrich_and_score_job
from elements import (
    handshake_find_apply_button,
    handshake_is_external_apply,
    handshake_find_submit_button,
    handshake_find_cover_letter_field,
    handshake_find_file_upload,
    handshake_find_job_description,
    handshake_find_gpa_field,
    find_unfilled_selects,
)


def login_handshake(page: Page, profile: dict):
    try:
        page.goto(
            "https://app.joinhandshake.com/login",
            wait_until="domcontentloaded",
            timeout=60_000,
        )
        page.wait_for_timeout(2000)
        print(f"Current URL after login goto: {page.url}")

        # SSO / saved session may have already landed us past the login screen
        if "joinhandshake.com" in page.url and "login" not in page.url:
            print("✅ Handshake: already logged in (session reused)")
            return

        if profile["handshake_email"] and profile["handshake_password"]:
            slow_type(page, "input[type='email']", profile["handshake_email"])
            page.click("button[type='submit'], button:has-text('Next')")
            human_pause(1200, 2000)
            slow_type(page, "input[type='password']", profile["handshake_password"])
            page.click("button[type='submit'], button:has-text('Sign in')")
            page.wait_for_url("**/home**", timeout=25_000)
            print("✅ Handshake: logged in")
        else:
            import sys
            if not sys.stdin.isatty():
                raise RuntimeError(
                    "HANDSHAKE_EMAIL / HANDSHAKE_PASSWORD not set and stdin is not a TTY "
                    "(running inside FastAPI or a background worker). "
                    "Set credentials in .env to enable headless login."
                )
            print("\n⚠️  Log into Handshake manually, press ENTER when ready.")
            input("   ENTER > ")

    except Exception as e:
        print(f"⚠️  Login page failed ({e})")
        try:
            page.screenshot(path="handshake_login_debug.png")
            print("   📸 Screenshot saved → handshake_login_debug.png")
        except Exception:
            pass

        # Fallback: navigate directly to the postings page — session may still be live
        print("   Trying postings page directly…")
        try:
            page.goto(
                "https://app.joinhandshake.com/stu/postings",
                wait_until="domcontentloaded",
                timeout=60_000,
            )
            page.wait_for_timeout(2000)
            print(f"   Fallback URL: {page.url}")
            if "joinhandshake.com" in page.url and "login" not in page.url:
                print("✅ Handshake: already logged in (fallback session reused)")
                return
        except Exception as e2:
            print(f"   Fallback navigation also failed ({e2})")

        import sys
        if not sys.stdin.isatty():
            raise RuntimeError(
                "Handshake login failed and stdin is not a TTY — cannot prompt for manual login."
            )
        print("   Log into Handshake manually, press ENTER when ready.")
        input("   ENTER > ")


def search_handshake(page: Page, query: str):
    q = query.replace(" ", "+")
    page.goto(
        f"https://app.joinhandshake.com/jobs?query={q}&job_type%5B%5D=3&sort_direction=desc&sort_column=created_at",
        wait_until="domcontentloaded",
        timeout=60_000,
    )
    page.wait_for_timeout(2000)
    human_pause(2000, 3500)


def collect_jobs(page: Page, max_count: int) -> list[dict]:
    jobs, seen = [], set()
    for _ in range(7):
        for card in page.query_selector_all(
            "[data-hook='jobs-card'], .job-listing-item, a[href*='/jobs/']"
        ):
            try:
                href = card.get_attribute("href") or ""
                text = card.inner_text().strip()
                key  = href or text[:60]
                if not key or key in seen:
                    continue
                seen.add(key)
                lines = [l.strip() for l in text.splitlines() if l.strip()]
                jobs.append({
                    "title":   lines[0] if lines else "Unknown",
                    "company": lines[1] if len(lines) > 1 else "Unknown",
                    "href":    href, "card": card,
                })
                if len(jobs) >= max_count:
                    return jobs
            except Exception:
                continue
        page.evaluate("window.scrollBy(0, 900)")
        human_pause(1000, 2000)
    return jobs


def fill_handshake_form(page: Page, company: str, role: str, cl: str, profile: dict) -> bool:
    api_key = profile.get("anthropic_api_key", "")

    for step in range(10):
        human_pause(700, 1400)

        # Resume
        try:
            upload = handshake_find_file_upload(page)
            if upload:
                upload.set_input_files(profile["resume_path"])
        except Exception:
            pass

        # Cover letter
        try:
            cl_field = handshake_find_cover_letter_field(page, api_key)
            if cl_field and not cl_field.input_value():
                cl_field.fill(cl)
                print("   📄 Cover letter inserted")
        except Exception:
            pass

        # GPA
        try:
            gpa_field = handshake_find_gpa_field(page)
            if gpa_field and not gpa_field.input_value():
                gpa_field.fill(profile["gpa"])
        except Exception:
            pass

        # Dropdowns
        for sel in find_unfilled_selects(page):
            try:
                sel.select_option(index=1)
            except Exception:
                pass

        # Advance
        kind, btn = handshake_find_submit_button(page, api_key)

        if kind == "submit":
            if profile["submit_applications"]:
                btn.click()
                print(f"   ✅ SUBMITTED → {company}")
            else:
                print(f"   🔍 DRY RUN → {company}")
                try:
                    page.get_by_role("button", name="Cancel").first.click()
                except Exception:
                    page.keyboard.press("Escape")
            return True

        if kind == "next":
            btn.click()
            continue

        print(f"   ⚠️  Stuck at step {step + 1} for {company}")
        page.keyboard.press("Escape")
        return False

    return False


# ── Fixtures ───────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def handshake_page(browser_context):
    page = browser_context.new_page()
    yield page
    page.close()


# ── Tests ──────────────────────────────────────────────────────────────────

def test_handshake_login(handshake_page, profile):
    login_handshake(handshake_page, profile)
    assert "joinhandshake.com" in handshake_page.url


def test_handshake_apply(handshake_page, profile):
    queries  = profile.get("search_queries", ["internship"])
    target   = profile["max_applications_per_platform"]
    applied  = skipped = filtered = external = dupes = 0

    for query in queries:
        if applied >= target:
            break
        print(f"\n🔎 Handshake: '{query}'")
        search_handshake(handshake_page, query)
        jobs = collect_jobs(handshake_page, max_count=target * 2)
        print(f"   Found {len(jobs)} cards")

        for job in jobs:
            if applied >= target:
                break
            title, company, href = job["title"], job["company"], job["href"]

            if api_check_duplicate(profile, title, company, "handshake"):
                print(f"⏭  Dupe: {title} @ {company}")
                dupes += 1
                continue

            print(f"\n▶  {title} @ {company}")

            try:
                if href:
                    url = f"https://app.joinhandshake.com{href}" if href.startswith("/") else href
                    handshake_page.goto(url, wait_until="domcontentloaded", timeout=60_000)
                    handshake_page.wait_for_timeout(2000)
                else:
                    job["card"].click()
                human_pause(1500, 2500)

                jd = handshake_find_job_description(handshake_page)

                ok, reason = passes_filters(f"{title} {jd}", profile)
                if not ok:
                    print(f"   🚫 {reason}")
                    api_record(profile, {"candidate_id": profile["candidate_id"],
                        "title": title, "company": company, "platform": "handshake",
                        "status": "blocked", "skip_reason": reason})
                    filtered += 1
                    handshake_page.go_back()
                    continue

                # Run full AI enrichment pipeline
                enriched = enrich_and_score_job(title, company, jd, profile)
                score    = enriched["score"]

                if score < profile["min_match_score"]:
                    api_record(profile, {"candidate_id": profile["candidate_id"],
                        "title": title, "company": company, "platform": "handshake",
                        "status": "low_score", "match_score": score,
                        "skip_reason": f"score {score} < {profile['min_match_score']}",
                        "raw_metadata": {"score_method": enriched["score_method"],
                                         "jd_skills": enriched["jd_skills"]}})
                    skipped += 1
                    handshake_page.go_back()
                    continue

                # Check for external apply using elements.py
                if handshake_is_external_apply(handshake_page):
                    print("   ↩  External application")
                    api_record(profile, {"candidate_id": profile["candidate_id"],
                        "title": title, "company": company, "platform": "handshake",
                        "status": "external", "match_score": score, "is_external": True})
                    external += 1
                    handshake_page.go_back()
                    continue

                apply_btn = handshake_find_apply_button(
                    handshake_page, profile.get("anthropic_api_key", "")
                )
                if not apply_btn:
                    print("   ↩  Apply button not found")
                    skipped += 1
                    handshake_page.go_back()
                    continue

                apply_btn.click()
                human_pause(1500, 2500)

                cl      = enriched["cover_letter"]
                success = fill_handshake_form(handshake_page, company, title, cl, profile)
                status  = "applied" if success else "error"

                api_record(profile, {
                    "candidate_id":      profile["candidate_id"],
                    "title":             title,
                    "company":           company,
                    "platform":          "handshake",
                    "status":            status,
                    "match_score":       score,
                    "description":       jd,
                    "url":               handshake_page.url,
                    "cover_letter_body": cl if success else None,
                    "ai_generated":      enriched["cl_provider"] != "template",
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

                human_pause(3000, 5500)

            except Exception as e:
                print(f"   ❌ Error: {e}")
                api_record(profile, {"candidate_id": profile["candidate_id"],
                    "title": title, "company": company, "platform": "handshake",
                    "status": "error", "skip_reason": str(e)})
                skipped += 1
                try:
                    handshake_page.keyboard.press("Escape")
                    handshake_page.go_back(wait_until="domcontentloaded")
                    human_pause(1000, 2000)
                except Exception:
                    pass

    print(f"\n{'━'*55}")
    print(f"Handshake ✅ {applied}  ⏭ {skipped}  🔗 {external}  🚫 {filtered}  🔄 {dupes}")
    print(f"{'━'*55}")


# ── Endpoint-callable entry point ─────────────────────────────────────────────

def discover_for_endpoint(keyword: str, location: str = "United States") -> int:
    """
    Single-keyword Handshake discover via Playwright.  Returns count of new jobs saved.
    Called from POST /discover endpoint.
    """
    from database.db import get_db_context
    from database.models import Job, Platform

    profile = dict(PROFILE)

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
            login_handshake(page, profile)
            search_handshake(page, keyword)
            cards = collect_jobs(page, max_count=100)
        finally:
            browser.close()

    saved = 0
    with get_db_context() as db:
        for card in cards:
            href    = card.get("href", "")
            title   = card.get("title", "Unknown")
            company = card.get("company", "Unknown")
            key     = href.strip() if href.strip() else (
                f"handshake::{company.lower().strip()}::{title.lower().strip()}"
            )
            ext_id  = "hs_" + hashlib.md5(key.encode()).hexdigest()[:20]

            if db.query(Job).filter(Job.external_id == ext_id).first():
                continue

            full_url = (
                f"https://app.joinhandshake.com{href}"
                if href.startswith("/") else href
            ) if href else None

            db.add(Job(
                external_id   = ext_id,
                title         = title[:500],
                company       = company[:500],
                platform      = Platform.handshake,
                url           = full_url,
                status        = "discovered",
                first_seen_at = datetime.utcnow(),
                last_seen_at  = datetime.utcnow(),
            ))
            saved += 1

    print(f"  [handshake] {saved} new jobs saved (keyword={keyword!r})")
    return saved
