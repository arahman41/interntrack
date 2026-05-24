"""
recruiter_outreach.py — LinkedIn recruiter discovery and DM generation.

Run:
  python recruiter_outreach.py

What it does:
  1. Fetches your recently applied companies from the InternTrack API
  2. Searches LinkedIn for technical/university recruiters at each company
  3. Scores each recruiter's relevance (0-100) based on their title
  4. Generates a personalized connection-request DM (Claude → Gemini → template)
  5. POSTs each recruiter + DM to /outreach/record — stored in DB, visible in dashboard

Volume control (set in .env or shell):
  OUTREACH_MAX_COMPANIES    — how many companies to target   (default: 10)
  OUTREACH_MAX_PER_COMPANY  — max recruiters per company     (default: 3)
  OUTREACH_MIN_SCORE        — skip recruiters below this     (default: 55)

Config comes from conftest.py PROFILE (reads .env automatically).
"""

from __future__ import annotations

import os
import re
import time
import urllib.parse
from typing import Optional

import requests
from playwright.sync_api import sync_playwright, Page

from conftest import PROFILE, human_pause, slow_fill
from ai_services import research_company, get_recruiter_context, _call_claude, _call_gemini


# ══════════════════════════════════════════════════════════════════════════════
#  Volume config
# ══════════════════════════════════════════════════════════════════════════════

MAX_COMPANIES    = int(os.environ.get("OUTREACH_MAX_COMPANIES",   "10"))
MAX_PER_COMPANY  = int(os.environ.get("OUTREACH_MAX_PER_COMPANY", "3"))
MIN_SCORE        = int(os.environ.get("OUTREACH_MIN_SCORE",       "55"))


# ══════════════════════════════════════════════════════════════════════════════
#  Recruiter relevance scoring
# ══════════════════════════════════════════════════════════════════════════════

# Ordered from most to least relevant for SWE internship outreach.
# First matching group wins.
_TITLE_SCORE_RULES: list[tuple[list[str], int]] = [
    (["technical recruiter", "engineering recruiter", "software recruiter",
      "tech recruiter", "developer recruiter"], 95),
    (["university recruiter", "campus recruiter", "early career",
      "early-career", "new grad", "student programs"], 90),
    (["talent acquisition", "ta partner", "ta manager", "recruiting lead",
      "recruiting manager", "head of recruiting", "head of talent"], 80),
    (["recruiter", "talent partner", "sourcer", "sourcing specialist",
      "hiring manager"], 70),
    (["people operations", "hr partner", "hrbp", "human resources",
      "people partner", "people team"], 55),
]


def score_recruiter(title: str) -> int:
    """Map a recruiter's job title to a 0-100 relevance score."""
    if not title:
        return 45
    t = title.lower()
    for keywords, score in _TITLE_SCORE_RULES:
        if any(kw in t for kw in keywords):
            return score
    return 40


# ══════════════════════════════════════════════════════════════════════════════
#  DM generation  (Claude → Gemini → template)
# ══════════════════════════════════════════════════════════════════════════════

# LinkedIn connection note hard limit is 300 chars.
DM_CHAR_LIMIT = 290


def generate_dm(
    recruiter_name: str,
    recruiter_title: str,
    company: str,
    profile: dict,
    company_intel: str = "",
    recruiter_context: str = "",
) -> tuple[str, str]:
    """
    Generate a short, personalized LinkedIn connection-request message.

    Returns (message_body, provider_used).
    provider_used is one of: "claude", "gemini", "template"
    """
    first     = recruiter_name.split()[0] if recruiter_name else "there"
    skills    = ", ".join(profile.get("skills", [])[:4])
    grad      = f"{profile.get('grad_month', '')} {profile.get('grad_year', '')}".strip()
    intel_ctx = (
        f"\nCOMPANY CONTEXT (use ONE specific detail if it fits naturally):\n{company_intel[:250]}"
        if company_intel else ""
    )
    recruiter_ctx = (
        f"\nRECRUITER CONTEXT (reference something specific if relevant):\n{recruiter_context[:200]}"
        if recruiter_context else ""
    )

    prompt = f"""Write a LinkedIn connection-request note from a student to a recruiter.

CANDIDATE:
Name: {profile["first_name"]} {profile["last_name"]}
University: {profile.get("university", "")} — {profile.get("degree", "")}
Graduating: {grad}
Skills: {skills}

RECRUITER:
Name: {first}
Title: {recruiter_title}
Company: {company}
{intel_ctx}{recruiter_ctx}

RULES:
- MAX {DM_CHAR_LIMIT} characters total (hard LinkedIn limit — count carefully)
- Start with "Hi {first},"
- Mention ONE skill that matches what {company} likely needs
- End with a soft ask: connect, chat, or learn about opportunities
- NO emojis, NO "I hope this message finds you well", NO corporate fluff
- Sound like a real person, not a template
- Output ONLY the message text, nothing else"""

    anthropic_key = profile.get("anthropic_api_key") or os.environ.get("ANTHROPIC_API_KEY", "")
    if anthropic_key:
        result = _call_claude(prompt, anthropic_key, max_tokens=100)
        if result:
            return result.strip()[:DM_CHAR_LIMIT], "claude"

    gemini_key = profile.get("gemini_api_key") or os.environ.get("GEMINI_API_KEY", "")
    if gemini_key:
        result = _call_gemini(prompt, gemini_key, max_tokens=100)
        if result:
            return result.strip()[:DM_CHAR_LIMIT], "gemini"

    # Hardcoded template fallback
    skill = profile.get("skills", ["software development"])[0]
    msg = (
        f"Hi {first}, I'm a {profile.get('degree', 'CS')} student graduating {grad} "
        f"with hands-on experience in {skill}. I'd love to connect and hear about "
        f"opportunities at {company}!"
    )
    return msg[:DM_CHAR_LIMIT], "template"


# ══════════════════════════════════════════════════════════════════════════════
#  InternTrack API helpers
# ══════════════════════════════════════════════════════════════════════════════

def _headers(profile: dict) -> dict:
    return {"X-API-Key": profile["api_key"], "Content-Type": "application/json"}


def get_applied_companies(profile: dict, limit: int = 100) -> list[str]:
    """
    Return a deduplicated list of companies from recent applied applications,
    most recent first.
    """
    try:
        resp = requests.get(
            f"{profile['api_base_url']}/applications",
            params={
                "candidate_id": profile["candidate_id"],
                "status": "applied",
                "limit": limit,
            },
            headers=_headers(profile),
            timeout=10,
        )
        apps = resp.json() if resp.status_code == 200 else []
        seen: set[str] = set()
        companies: list[str] = []
        for a in apps:
            company = ((a.get("job") or {}).get("company") or "").strip()
            if company and company.lower() not in seen:
                seen.add(company.lower())
                companies.append(company)
        return companies
    except Exception as e:
        print(f"   ⚠️  Could not fetch companies from API: {e}")
        return []


def post_outreach_record(profile: dict, recruiter: dict, message_body: str) -> bool:
    """POST one recruiter + DM to /outreach/record. Returns True on success."""
    try:
        resp = requests.post(
            f"{profile['api_base_url']}/outreach/record",
            json={
                "candidate_id":    profile["candidate_id"],
                "linkedin_url":    recruiter["linkedin_url"],
                "full_name":       recruiter["full_name"],
                "title":           recruiter.get("title"),
                "company":         recruiter.get("company"),
                "relevance_score": recruiter.get("relevance_score"),
                "message_body":    message_body,
            },
            headers=_headers(profile),
            timeout=10,
        )
        return resp.status_code in (200, 201)
    except Exception as e:
        print(f"   ⚠️  API post failed: {e}")
        return False


# ══════════════════════════════════════════════════════════════════════════════
#  LinkedIn automation helpers
# ══════════════════════════════════════════════════════════════════════════════

def linkedin_login(page: Page, profile: dict) -> bool:
    """
    Log in to LinkedIn. Returns True on success.
    Handles the standard email/password flow; pauses if a checkpoint appears.
    """
    email    = profile.get("linkedin_email", "")
    password = profile.get("linkedin_password", "")
    if not email or not password:
        print("   ❌ LINKEDIN_EMAIL / LINKEDIN_PASSWORD not set in .env")
        return False

    page.goto("https://www.linkedin.com/login", wait_until="domcontentloaded")
    human_pause(800, 1500)

    try:
        email_el = (
            page.get_by_label("Email or phone").first
            or page.query_selector("input[name='session_key']")
        )
        email_el.click()
        slow_fill(email_el, email)
        human_pause(300, 600)

        pw_el = (
            page.get_by_label("Password").first
            or page.query_selector("input[name='session_password']")
        )
        pw_el.click()
        slow_fill(pw_el, password)
        human_pause(400, 700)

        page.keyboard.press("Enter")
        page.wait_for_load_state("domcontentloaded", timeout=15000)
        human_pause(1500, 2500)

        if "checkpoint" in page.url or "challenge" in page.url:
            print("   ⚠️  LinkedIn security checkpoint — solve it in the browser (30s)…")
            human_pause(28000, 32000)

        on_feed = (
            "feed" in page.url
            or "mynetwork" in page.url
            or page.query_selector("[data-test-global-nav]") is not None
        )
        if on_feed:
            print("   ✅ LinkedIn login OK")
            return True

        print(f"   ⚠️  Unexpected page after login: {page.url}")
        return False

    except Exception as e:
        print(f"   ❌ Login error: {e}")
        return False


def _extract_profile_url(el) -> str:
    """Pull the canonical /in/ URL from a search result card."""
    try:
        for link in el.query_selector_all("a[href*='/in/']"):
            href = link.get_attribute("href") or ""
            m = re.search(r"(/in/[^/?#]+)", href)
            if m:
                return "https://www.linkedin.com" + m.group(1)
    except Exception:
        pass
    return ""


def _text(el, selectors: list[str]) -> str:
    """Return inner text of the first matching selector inside el."""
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


def search_linkedin_recruiters(
    page: Page,
    company: str,
    profile: dict,
    max_results: int = MAX_PER_COMPANY,
) -> list[dict]:
    """
    Navigate to LinkedIn People search and extract recruiters for a company.
    Returns a list of dicts: {full_name, title, company, linkedin_url, relevance_score}.
    """
    query = urllib.parse.quote(f'"{company}" recruiter')
    url   = (
        f"https://www.linkedin.com/search/results/people/"
        f"?keywords={query}&origin=SWITCH_SEARCH_VERTICAL"
    )
    print(f"\n   🔍 Searching: {company}")
    page.goto(url, wait_until="domcontentloaded")
    human_pause(2000, 3500)

    # Trigger lazy-load
    page.mouse.wheel(0, 500)
    human_pause(800, 1400)

    # Try several result-container selectors (LinkedIn changes these frequently)
    result_els = []
    for sel in [
        ".reusable-search__result-container",
        "li.artdeco-list__item",
        ".entity-result__item",
        "[data-chameleon-result-urn]",
    ]:
        result_els = page.query_selector_all(sel)
        if result_els:
            break

    if not result_els:
        print(f"   ⚠️  No results found for {company}")
        return []

    recruiters: list[dict] = []
    for el in result_els:
        if len(recruiters) >= max_results:
            break
        try:
            linkedin_url = _extract_profile_url(el)
            if not linkedin_url:
                continue

            # Name — LinkedIn sometimes anonymises non-connections
            full_name = _text(el, [
                ".entity-result__title-text",
                "[data-anonymize='person-name']",
                "span.actor-name",
                "span[aria-hidden='true']",
            ])
            if not full_name or "linkedin member" in full_name.lower():
                continue

            # Title
            title = _text(el, [
                ".entity-result__primary-subtitle",
                "[data-anonymize='job-title']",
                ".subline-level-1",
            ])

            # Company (secondary line) — sometimes baked into the title as "… at Company"
            company_found = _text(el, [
                ".entity-result__secondary-subtitle",
                "[data-anonymize='company-name']",
                ".subline-level-2",
            ])
            if not company_found and " at " in title:
                parts = title.rsplit(" at ", 1)
                title         = parts[0].strip()
                company_found = parts[1].strip()
            if not company_found:
                company_found = company

            relevance = score_recruiter(title)
            if relevance < MIN_SCORE:
                continue

            recruiters.append({
                "full_name":       full_name,
                "title":           title,
                "company":         company_found,
                "linkedin_url":    linkedin_url,
                "relevance_score": relevance,
            })
        except Exception as e:
            print(f"   ⚠️  Parse error on result card: {e}")
            continue

        human_pause(200, 500)

    print(f"   ✅ Found {len(recruiters)} recruiter(s)")
    return recruiters


# ══════════════════════════════════════════════════════════════════════════════
#  Standalone search  (called directly by the FastAPI endpoint)
# ══════════════════════════════════════════════════════════════════════════════

def find_recruiters_for_endpoint(
    company:     str,
    profile:     dict,
    max_results: int = 10,
) -> list[dict]:
    """
    Launch a fresh browser, log in to LinkedIn, search for recruiters at
    `company`, and return results.  Designed to be called from a FastAPI
    sync endpoint (FastAPI runs sync routes in a thread pool automatically).

    Raises RuntimeError with a human-readable message on login failure.
    """
    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )
        context = browser.new_context(
            viewport={"width": 1440, "height": 900},
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/121.0.0.0 Safari/537.36"
            ),
        )
        context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
        )
        page = context.new_page()
        try:
            if not linkedin_login(page, profile):
                raise RuntimeError(
                    "LinkedIn login failed — set LINKEDIN_EMAIL and "
                    "LINKEDIN_PASSWORD in .env and restart the server."
                )
            return search_linkedin_recruiters(
                page, company, profile, max_results=max_results
            )
        finally:
            browser.close()


# ══════════════════════════════════════════════════════════════════════════════
#  Main pipeline
# ══════════════════════════════════════════════════════════════════════════════

def run_outreach(profile: dict | None = None) -> dict:
    """
    Run the full recruiter outreach pipeline.

    Returns a summary dict:
      {"companies_scanned": int, "recruiters_found": int,
       "dms_queued": int, "skipped": int}

    Can be imported and called with a custom profile dict, or run directly
    (uses PROFILE from conftest.py).
    """
    if profile is None:
        profile = PROFILE

    summary = {
        "companies_scanned": 0,
        "recruiters_found":  0,
        "dms_queued":        0,
        "skipped":           0,
    }

    print("\n" + "═" * 62)
    print("  InternTrack — Recruiter Outreach")
    print("═" * 62)

    # 1. Collect target companies from recent applications
    companies = get_applied_companies(profile, limit=100)
    if not companies:
        print(
            "   ⚠️  No applied companies found.\n"
            "       Run test_linkedin.py / test_handshake.py first to build up applications."
        )
        return summary

    companies = companies[:MAX_COMPANIES]
    preview   = ", ".join(companies[:5]) + ("…" if len(companies) > 5 else "")
    print(f"   🎯 Targeting {len(companies)} company/companies: {preview}")
    print(f"   ⚙️  Limits — max recruiters/company: {MAX_PER_COMPANY}  min score: {MIN_SCORE}")

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )
        context = browser.new_context(
            viewport={"width": 1440, "height": 900},
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/121.0.0.0 Safari/537.36"
            ),
        )
        context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
        )
        page = context.new_page()

        # 2. Log in to LinkedIn
        if not linkedin_login(page, profile):
            print("   ❌ Login failed — aborting outreach run.")
            browser.close()
            return summary

        # 3. Process each company
        for company in companies:
            summary["companies_scanned"] += 1
            human_pause(2500, 4500)  # polite pause between companies

            recruiters = search_linkedin_recruiters(
                page, company, profile, max_results=MAX_PER_COMPANY
            )
            summary["recruiters_found"] += len(recruiters)

            # Company intel for DM personalisation (Tavily, cached per session)
            company_intel = research_company(company, profile)

            for rec in recruiters:
                recruiter_ctx = get_recruiter_context(rec["full_name"], rec["company"])
                msg, provider = generate_dm(
                    recruiter_name     = rec["full_name"],
                    recruiter_title    = rec.get("title", ""),
                    company            = rec["company"],
                    profile            = profile,
                    company_intel      = company_intel,
                    recruiter_context  = recruiter_ctx,
                )

                name_label = f"{rec['full_name']} ({rec.get('title', '—')})"
                print(
                    f"   📨 {name_label}\n"
                    f"      score={rec['relevance_score']}  provider={provider}\n"
                    f"      \"{msg[:90]}{'…' if len(msg) > 90 else ''}\""
                )

                if post_outreach_record(profile, rec, msg):
                    summary["dms_queued"] += 1
                else:
                    summary["skipped"] += 1

        browser.close()

    # 4. Final summary
    print("\n" + "─" * 62)
    print(
        f"  ✅  Done — "
        f"companies: {summary['companies_scanned']}  "
        f"recruiters found: {summary['recruiters_found']}  "
        f"DMs queued: {summary['dms_queued']}  "
        f"skipped: {summary['skipped']}"
    )
    print("─" * 62 + "\n")
    return summary


if __name__ == "__main__":
    run_outreach()
