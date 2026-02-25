"""
test_handshake.py — finds internships on Handshake and applies to those
that have a native Handshake application (no external redirect required).

Run alone:   pytest test_handshake.py -v -s
"""

import time
import pytest
from playwright.sync_api import Page
from conftest import CONFIG, render_cover_letter


# ─────────────────────────────────────────────────────────────────────────────
#  Helpers
# ─────────────────────────────────────────────────────────────────────────────

def slow_type(page: Page, selector: str, text: str):
    page.click(selector)
    page.fill(selector, "")
    for char in text:
        page.keyboard.type(char, delay=60)


def login_handshake(page: Page):
    page.goto("https://app.joinhandshake.com/login", wait_until="networkidle")

    if CONFIG["handshake_email"] and CONFIG["handshake_password"]:
        try:
            slow_type(page, "input[name='email'], input[type='email']", CONFIG["handshake_email"])
            page.click("button[type='submit'], button:has-text('Next')")
            time.sleep(1.5)
            slow_type(page, "input[type='password']", CONFIG["handshake_password"])
            page.click("button[type='submit'], button:has-text('Sign in')")
            page.wait_for_url("**/home**", timeout=20_000)
            print("✅ Logged into Handshake automatically.")
        except Exception as e:
            print(f"⚠️  Auto-login failed ({e}). Please log in manually.")
            input("   Press ENTER once you are logged in > ")
    else:
        print(
            "\n⚠️  No Handshake credentials set.\n"
            "   Please log in manually in the browser window, then press ENTER here."
        )
        input("   Press ENTER once you are logged in > ")


def search_handshake_jobs(page: Page, query: str):
    """Navigate to Handshake job search filtered to internships."""
    encoded = query.replace(" ", "+")
    # job_type=3 is Internship on Handshake
    url = (
        f"https://app.joinhandshake.com/jobs?"
        f"query={encoded}&job_type%5B%5D=3&sort_direction=desc&sort_column=created_at"
    )
    page.goto(url, wait_until="networkidle")
    time.sleep(2)


def collect_handshake_jobs(page: Page, max_count: int) -> list[dict]:
    """Collect job listings from Handshake search results."""
    jobs = []
    seen = set()

    for scroll_attempt in range(6):
        cards = page.query_selector_all(
            "[data-hook='jobs-card'], .job-listing-item, article[class*='job']"
        )

        if not cards:
            # Fallback: grab any link that looks like a job
            cards = page.query_selector_all("a[href*='/jobs/']")

        for card in cards:
            try:
                href = card.get_attribute("href") or ""
                if "/jobs/" not in href:
                    href = ""

                text = card.inner_text().strip()
                key = href or text[:50]
                if key in seen or not key:
                    continue
                seen.add(key)

                lines = [l.strip() for l in text.splitlines() if l.strip()]
                title = lines[0] if lines else "Unknown Role"
                company = lines[1] if len(lines) > 1 else "Unknown Company"

                jobs.append({
                    "title": title,
                    "company": company,
                    "href": href,
                    "card": card,
                })

                if len(jobs) >= max_count:
                    return jobs
            except Exception:
                continue

        page.evaluate("window.scrollBy(0, 900)")
        time.sleep(1.5)

    return jobs


def is_native_handshake_apply(page: Page) -> bool:
    """
    Return True if this job has a native Handshake apply button
    (i.e. NOT an external application link).
    """
    # External apply buttons usually say "Apply Externally" or link away
    external = page.query_selector(
        "a[href*='external'], button:has-text('Apply Externally'), "
        "a:has-text('Apply on company site')"
    )
    native = page.query_selector(
        "button:has-text('Apply'), button[data-hook='apply-button']"
    )

    if external:
        return False
    if native:
        return True
    return False


def fill_handshake_application(page: Page, company: str, role: str) -> bool:
    """Fill Handshake's native application modal."""
    time.sleep(1.5)
    step = 0
    max_steps = 8

    while step < max_steps:
        step += 1
        time.sleep(1)

        # ── Resume ────────────────────────────────────────────────────────
        try:
            file_input = page.query_selector("input[type='file']")
            if file_input:
                file_input.set_input_files(CONFIG["resume_path"])
        except Exception:
            pass

        # ── Cover letter ──────────────────────────────────────────────────
        try:
            cl_area = page.query_selector(
                "textarea[placeholder*='cover'], textarea[name*='cover'], textarea"
            )
            if cl_area and cl_area.is_visible():
                cl_text = render_cover_letter(company, role)
                cl_area.fill(cl_text)
                print(f"   📄 Cover letter filled for {company}")
        except Exception:
            pass

        # ── Availability / start date dropdowns ───────────────────────────
        try:
            selects = page.query_selector_all("select")
            for sel in selects:
                options = sel.query_selector_all("option")
                if options and len(options) > 1:
                    # Pick the second option (skip placeholder)
                    sel.select_option(index=1)
        except Exception:
            pass

        # ── GPA numeric input ─────────────────────────────────────────────
        try:
            gpa_input = page.query_selector("input[placeholder*='GPA'], input[name*='gpa']")
            if gpa_input and gpa_input.is_visible():
                gpa_input.fill("3.7")
        except Exception:
            pass

        # ── Submit / Next ─────────────────────────────────────────────────
        if _click_button(page, "Submit Application"):
            if CONFIG["submit_applications"]:
                print(f"   ✅ Submitted Handshake application to {company}!")
            else:
                print(f"   🔍 DRY RUN — would have submitted to {company}. Closing.")
                _click_button(page, "Cancel")
                page.keyboard.press("Escape")
            return True

        if _click_button(page, "Next"):
            continue

        if _click_button(page, "Continue"):
            continue

        print(f"   ⚠️  Stuck at step {step} for {company}. Skipping.")
        page.keyboard.press("Escape")
        return False

    return False


def _click_button(page: Page, label: str) -> bool:
    try:
        btn = page.get_by_role("button", name=label, exact=False).first
        if btn and btn.is_visible():
            btn.click()
            return True
    except Exception:
        pass
    return False


# ─────────────────────────────────────────────────────────────────────────────
#  Tests
# ─────────────────────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def handshake_page(browser_context):
    page = browser_context.new_page()
    yield page
    page.close()


def test_handshake_login(handshake_page, config):
    login_handshake(handshake_page)
    assert "joinhandshake.com" in handshake_page.url


def test_handshake_apply(handshake_page, config):
    """Find native Handshake internships and apply to them."""
    query = config["search_query"]
    max_apps = config["max_applications_per_platform"]

    search_handshake_jobs(handshake_page, query)

    jobs = collect_handshake_jobs(handshake_page, max_count=max_apps * 2)
    print(f"\n🔎 Found {len(jobs)} Handshake jobs for '{query}'")
    assert len(jobs) > 0, "No jobs found — check your search query or login."

    applied_count = 0
    skipped_count = 0
    external_count = 0

    for job in jobs:
        if applied_count >= max_apps:
            break

        title = job["title"]
        company = job["company"]
        href = job["href"]
        print(f"\n▶  {title} @ {company}")

        try:
            # Navigate to the job detail page
            if href:
                full_url = f"https://app.joinhandshake.com{href}" if href.startswith("/") else href
                handshake_page.goto(full_url, wait_until="networkidle")
            else:
                job["card"].click()
                time.sleep(2)

            time.sleep(1.5)

            if not is_native_handshake_apply(handshake_page):
                print("   ↩  External application required — skipping.")
                external_count += 1
                handshake_page.go_back()
                time.sleep(1)
                continue

            # Click the Apply button
            apply_btn = handshake_page.query_selector(
                "button:has-text('Apply'), button[data-hook='apply-button']"
            )
            if not apply_btn:
                print("   ↩  Apply button not found.")
                skipped_count += 1
                handshake_page.go_back()
                continue

            apply_btn.click()
            time.sleep(2)

            success = fill_handshake_application(handshake_page, company, title)
            if success:
                applied_count += 1
            else:
                skipped_count += 1

            time.sleep(3)

        except Exception as e:
            print(f"   ❌ Error: {e}")
            skipped_count += 1
            try:
                handshake_page.keyboard.press("Escape")
                handshake_page.go_back(wait_until="networkidle")
            except Exception:
                pass

    print(f"\n{'='*50}")
    print(
        f"Handshake Summary: ✅ Applied: {applied_count}  "
        f"⏭ Skipped: {skipped_count}  🔗 External (skipped): {external_count}"
    )
    print(f"{'='*50}")
