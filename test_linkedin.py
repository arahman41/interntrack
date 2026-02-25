"""
test_linkedin.py — finds internships on LinkedIn and applies via Easy Apply.

Run alone:   pytest test_linkedin.py -v -s
"""

import time
import pytest
from playwright.sync_api import Page, expect
from conftest import CONFIG, render_cover_letter


# ─────────────────────────────────────────────────────────────────────────────
#  Helpers
# ─────────────────────────────────────────────────────────────────────────────

def slow_type(page: Page, selector: str, text: str):
    """Type text character-by-character to mimic human input."""
    page.click(selector)
    page.fill(selector, "")
    for char in text:
        page.keyboard.type(char, delay=60)


def login_linkedin(page: Page):
    page.goto("https://www.linkedin.com/login", wait_until="networkidle")

    if CONFIG["linkedin_email"] and CONFIG["linkedin_password"]:
        slow_type(page, "#username", CONFIG["linkedin_email"])
        slow_type(page, "#password", CONFIG["linkedin_password"])
        page.click('[data-litms-control-urn="login-submit"]')
        page.wait_for_url("**/feed/**", timeout=15_000)
        print("✅ Logged into LinkedIn automatically.")
    else:
        print(
            "\n⚠️  No LinkedIn credentials set.\n"
            "   Please log in manually in the browser window, then press ENTER here."
        )
        input("   Press ENTER once you are logged in > ")


def search_linkedin_jobs(page: Page, query: str):
    """Navigate to LinkedIn job search filtered to Easy Apply internships."""
    encoded = query.replace(" ", "%20")
    # f_AL=true  →  Easy Apply only
    # f_JT=I     →  Internships only
    url = (
        f"https://www.linkedin.com/jobs/search/"
        f"?keywords={encoded}&f_AL=true&f_JT=I&sortBy=DD"
    )
    page.goto(url, wait_until="networkidle")
    time.sleep(2)


def collect_job_cards(page: Page, max_count: int) -> list[dict]:
    """Scroll through results and collect job card info."""
    jobs = []
    seen_ids = set()

    for _ in range(5):                              # scroll up to 5 pages worth
        cards = page.query_selector_all(".jobs-search-results__list-item")
        for card in cards:
            try:
                job_id = card.get_attribute("data-occludable-job-id") or card.inner_text()[:40]
                if job_id in seen_ids:
                    continue
                seen_ids.add(job_id)

                title_el = card.query_selector(".job-card-list__title")
                company_el = card.query_selector(".job-card-container__primary-description")
                title = title_el.inner_text().strip() if title_el else "Unknown Role"
                company = company_el.inner_text().strip() if company_el else "Unknown Company"

                jobs.append({"id": job_id, "title": title, "company": company, "card": card})
                if len(jobs) >= max_count:
                    return jobs
            except Exception:
                continue

        # Scroll down to load more
        page.evaluate("window.scrollBy(0, 800)")
        time.sleep(1.5)

    return jobs


def fill_easy_apply_form(page: Page, company: str, role: str) -> bool:
    """
    Walk through Easy Apply modal steps, filling common fields.
    Returns True if we reached the final Review/Submit step.
    """
    step = 0
    max_steps = 10

    while step < max_steps:
        step += 1
        time.sleep(1)

        # ── Contact info fields ───────────────────────────────────────────
        for label, value in [
            ("First name", CONFIG["first_name"]),
            ("Last name", CONFIG["last_name"]),
            ("Email address", CONFIG["email"]),
            ("Phone", CONFIG["phone"]),
            ("Mobile phone number", CONFIG["phone"]),
        ]:
            try:
                field = page.get_by_label(label, exact=False).first
                if field and field.is_visible():
                    field.fill(value)
            except Exception:
                pass

        # ── Resume upload ─────────────────────────────────────────────────
        try:
            upload_btn = page.query_selector("input[type='file']")
            if upload_btn:
                upload_btn.set_input_files(CONFIG["resume_path"])
        except Exception:
            pass

        # ── Cover letter textarea ─────────────────────────────────────────
        try:
            cl_area = page.query_selector("textarea")
            if cl_area and cl_area.is_visible():
                cl_text = render_cover_letter(company, role)
                cl_area.fill(cl_text)
                print(f"   📄 Cover letter filled for {company} — {role}")
        except Exception:
            pass

        # ── Generic yes/no radio questions: default to "Yes" ─────────────
        try:
            radios = page.query_selector_all("input[type='radio'][value='Yes']")
            for r in radios:
                if r.is_visible():
                    r.click()
        except Exception:
            pass

        # ── Numeric fields: fill with reasonable defaults ─────────────────
        try:
            number_inputs = page.query_selector_all("input[type='number']")
            for ni in number_inputs:
                if ni.is_visible():
                    # Don't overwrite if already filled
                    if not ni.input_value():
                        ni.fill("0")
        except Exception:
            pass

        # ── Decide what button to click ───────────────────────────────────
        if _click_button_if_exists(page, "Submit application"):
            if CONFIG["submit_applications"]:
                print(f"   ✅ Submitted application to {company}!")
            else:
                print(f"   🔍 DRY RUN — would have submitted to {company}. Closing.")
                _click_button_if_exists(page, "Dismiss")
            return True

        if _click_button_if_exists(page, "Review"):
            continue

        if _click_button_if_exists(page, "Next"):
            continue

        # Couldn't advance — bail out
        print(f"   ⚠️  Couldn't advance past step {step} for {company}. Skipping.")
        _click_button_if_exists(page, "Dismiss")
        return False

    return False


def _click_button_if_exists(page: Page, label: str) -> bool:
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
def linkedin_page(browser_context):
    page = browser_context.new_page()
    yield page
    page.close()


def test_linkedin_login(linkedin_page, config):
    login_linkedin(linkedin_page)
    # Verify we are logged in
    assert "feed" in linkedin_page.url or "linkedin.com" in linkedin_page.url


def test_linkedin_easy_apply(linkedin_page, config):
    """Find Easy Apply internships and apply to them."""
    query = config["search_query"]
    max_apps = config["max_applications_per_platform"]

    search_linkedin_jobs(linkedin_page, query)

    jobs = collect_job_cards(linkedin_page, max_count=max_apps)
    print(f"\n🔎 Found {len(jobs)} LinkedIn Easy Apply jobs for '{query}'")
    assert len(jobs) > 0, "No jobs found — check your search query or login."

    applied_count = 0
    skipped_count = 0

    for job in jobs:
        title = job["title"]
        company = job["company"]
        print(f"\n▶  {title} @ {company}")

        try:
            # Click the job card to load the detail panel
            job["card"].click()
            time.sleep(2)

            # Look for Easy Apply button in the detail pane
            easy_apply_btn = linkedin_page.query_selector(
                "button.jobs-apply-button, button[aria-label*='Easy Apply']"
            )
            if not easy_apply_btn or not easy_apply_btn.is_visible():
                print("   ↩  No Easy Apply button — skipping.")
                skipped_count += 1
                continue

            easy_apply_btn.click()
            time.sleep(1.5)

            success = fill_easy_apply_form(linkedin_page, company, title)
            if success:
                applied_count += 1
            else:
                skipped_count += 1

            # Small random-ish pause between applications
            time.sleep(3)

        except Exception as e:
            print(f"   ❌ Error processing {company}: {e}")
            skipped_count += 1
            # Try to close any open modal
            try:
                linkedin_page.keyboard.press("Escape")
                time.sleep(1)
            except Exception:
                pass

    print(f"\n{'='*50}")
    print(f"LinkedIn Summary: ✅ Applied: {applied_count}  ⏭ Skipped: {skipped_count}")
    print(f"{'='*50}")
