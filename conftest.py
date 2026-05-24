"""
conftest.py — Config, API client, and pytest fixtures.
AI logic lives in ai_services.py.
All secrets come from .env.
"""

import os
import random
import time
import requests as http_requests
import pytest
from dotenv import load_dotenv
from playwright.sync_api import sync_playwright

load_dotenv()

PROFILE = {
    # ── Search ────────────────────────────────────────────────────────────────
    "search_queries": [
        "software engineering internship",
        "backend engineering intern",
        "SWE intern 2026",
        "SDET intern",
        "QA automation intern",
        "test automation engineer intern",
        "AI engineer intern",
        "ML engineer intern",
        "Python developer intern",
        "data analyst intern",
        "data science intern",
        "business analyst intern",
        "decision science intern",
        "data engineering intern",
        "product management intern",
        "APM intern",
        "associate product manager intern",
        "technical product manager intern",
        "product analyst intern",
        "summer 2026 internship",
        "graduate intern",
        "MS intern",
        "CPT internship",
        "paid internship computer science",
    ],
    "location": "United States",

    # ── Candidate DB id (set after running setup_candidate.py) ───────────────
    "candidate_id": int(os.environ.get("CANDIDATE_ID", "1")),

    # ── Personal info (loaded from .env) ─────────────────────────────────────
    "first_name":    os.environ.get("FIRST_NAME", "Your"),
    "last_name":     os.environ.get("LAST_NAME", "Name"),
    "email":         os.environ.get("CANDIDATE_EMAIL", "you@email.com"),
    "phone":         os.environ.get("PHONE", "555-555-5555"),
    "linkedin_url":  os.environ.get("LINKEDIN_URL", ""),
    "portfolio_url": os.environ.get("PORTFOLIO_URL", ""),

    # ── Education (set these in .env) ─────────────────────────────────────────
    "university":  os.environ.get("UNIVERSITY", ""),
    "degree":      os.environ.get("DEGREE", ""),
    "gpa":         os.environ.get("GPA", ""),
    "grad_month":  os.environ.get("GRAD_MONTH", ""),
    "grad_year":   os.environ.get("GRAD_YEAR", ""),

    # ── Skills & headline (set SKILLS as comma-separated in .env) ─────────────
    "years_experience": os.environ.get("YEARS_EXPERIENCE", "1"),
    "skills": [
        s.strip()
        for s in os.environ.get("SKILLS", "").split(",")
        if s.strip()
    ],
    "headline": os.environ.get("HEADLINE", ""),

    # ── Resume ────────────────────────────────────────────────────────────────
    "resume_path": os.environ.get("RESUME_PATH", ""),

    # ── Platform credentials ───────────────────────────────────────────────────
    "linkedin_email":     os.environ.get("LINKEDIN_EMAIL", ""),
    "linkedin_password":  os.environ.get("LINKEDIN_PASSWORD", ""),
    "handshake_email":    os.environ.get("HANDSHAKE_EMAIL", ""),
    "handshake_password": os.environ.get("HANDSHAKE_PASSWORD", ""),

    # ── AI provider keys (all optional — system degrades gracefully) ──────────
    "anthropic_api_key":   os.environ.get("ANTHROPIC_API_KEY", ""),
    "gemini_api_key":      os.environ.get("GEMINI_API_KEY", ""),
    "cohere_api_key":      os.environ.get("COHERE_API_KEY", ""),
    "tavily_api_key":      os.environ.get("TAVILY_API_KEY", ""),
    "huggingface_api_key": os.environ.get("HUGGINGFACE_API_KEY", ""),

    # ── InternTrack API ───────────────────────────────────────────────────────
    "api_key":      os.environ.get("API_KEY", ""),
    "api_base_url": os.environ.get("API_BASE_URL", "http://localhost:8000"),

    # ── Filters ───────────────────────────────────────────────────────────────
    "keyword_blocklist": ["unpaid", "no sponsorship", "10+ years", "senior only"],
    "keyword_allowlist": [],
    "min_match_score":   40,

    # ── Behaviour ─────────────────────────────────────────────────────────────
    "max_applications_per_platform": 10,
    "submit_applications": False,

    # linkedin_mode controls what test_linkedin.py does:
    #   "discover" — scroll listings, save to DB, never click Apply  (default)
    #   "apply"    — full Easy Apply pipeline (honours submit_applications flag)
    # Override via: LINKEDIN_MODE=apply python -m pytest test_linkedin.py -v -s
    "linkedin_mode": os.environ.get("LINKEDIN_MODE", "discover"),
}


# ══════════════════════════════════════════════════════════════════════════════
#  InternTrack API client
# ══════════════════════════════════════════════════════════════════════════════

def _api_headers(profile: dict) -> dict:
    return {"X-API-Key": profile["api_key"], "Content-Type": "application/json"}


def api_record(profile: dict, payload: dict) -> bool:
    try:
        resp = http_requests.post(
            f"{profile['api_base_url']}/automation/record",
            json=payload,
            headers=_api_headers(profile),
            timeout=10,
        )
        if resp.status_code in (200, 201):
            return True
        print(f"   API {resp.status_code}: {resp.text[:200]}")
        return False
    except Exception as e:
        print(f"   API error: {e}")
        return False


def api_check_duplicate(profile: dict, title: str, company: str, platform: str) -> bool:
    try:
        resp = http_requests.get(
            f"{profile['api_base_url']}/applications/exists",
            params={"candidate_id": profile["candidate_id"],
                    "title": title, "company": company, "platform": platform},
            headers=_api_headers(profile),
            timeout=8,
        )
        return resp.status_code == 200 and resp.json().get("exists", False)
    except Exception:
        return False


# ══════════════════════════════════════════════════════════════════════════════
#  Filters
# ══════════════════════════════════════════════════════════════════════════════

def passes_filters(text: str, profile: dict) -> tuple[bool, str]:
    text_lower = text.lower()
    for word in profile.get("keyword_blocklist", []):
        if word.lower() in text_lower:
            return False, f"blocked keyword: '{word}'"
    allowlist = profile.get("keyword_allowlist", [])
    if allowlist and not any(w.lower() in text_lower for w in allowlist):
        return False, "no allowlist keyword matched"
    return True, "ok"


# ══════════════════════════════════════════════════════════════════════════════
#  Human-like browser input
# ══════════════════════════════════════════════════════════════════════════════

def human_pause(min_ms: int = 600, max_ms: int = 1800):
    time.sleep(random.uniform(min_ms / 1000, max_ms / 1000))


def slow_type(page, selector: str, text: str):
    page.click(selector)
    page.fill(selector, "")
    for char in text:
        page.keyboard.type(char, delay=random.randint(40, 120))


def slow_fill(el, text: str):
    try:
        el.click()
        el.fill("")
        for char in text:
            el.press(char)
            time.sleep(random.uniform(0.04, 0.12))
    except Exception as e:
        print(f"   slow_fill keystroke warning: {e} — falling back to fill()")
        try:
            el.fill(text)
        except Exception as e2:
            print(f"   slow_fill fallback also failed: {e2}")


# ══════════════════════════════════════════════════════════════════════════════
#  Pytest fixtures
# ══════════════════════════════════════════════════════════════════════════════

@pytest.fixture(scope="session")
def profile():
    return PROFILE


@pytest.fixture(scope="session")
def browser_context():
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
        yield context
        browser.close()
