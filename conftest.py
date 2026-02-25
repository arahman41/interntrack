"""
conftest.py — shared fixtures and configuration for internship automation.
Run with: pytest test_apply.py -v -s
"""

import pytest
from playwright.sync_api import sync_playwright

# ─────────────────────────────────────────────
#  ✏️  EDIT THESE FIELDS BEFORE RUNNING
# ─────────────────────────────────────────────

CONFIG = {
    # What kind of internship to search for
    "search_query": "software engineering internship",

    # How many jobs to attempt per platform (keeps things manageable)
    "max_applications_per_platform": 10,

    # Your LinkedIn credentials (or leave blank and log in manually)
    "linkedin_email": "ateeq.rahman19@outlook.com",
    "linkedin_password": "B@t3manxoxo69",

    # Your Handshake credentials
    "handshake_email": "",
    "handshake_password": "",

    # Your personal info for form auto-fill
    "first_name": "Ateeq",
    "last_name": "Ur Rahman",
    "email": "arahman41@binghamton.edu.com",
    "phone": "346-824-4455",
    "university": "Binghamton University SUNY",
    "graduation_year": "2026",
    "linkedin_url": "https://linkedin.com/in/ateeqrahman19",
    "resume_path": "C:\\Users\\ateeq\\OneDrive\\Pictures\\Student documents\\Bing Docs\\Class docs\\personal projects\\job automator\\Ateeq Resume latest.pdf",   # ← REQUIRED

    # Slow down actions so the site doesn't flag you as a bot (ms)
    "slow_mo": 800,

    # Set to True to actually click Submit. False = dry run (reviews only)
    "submit_applications": False,
}

# ─────────────────────────────────────────────
#  Generic cover letter template
#  {company} and {role} are replaced automatically per job.
#  Edit the body to match your background.
# ─────────────────────────────────────────────

COVER_LETTER_TEMPLATE = """
Dear Hiring Team at {company},

I am writing to express my enthusiasm for the {role} position. As a student at {university} pursuing a degree in Computer Science (graduating {grad_year}), I have developed strong technical skills and a passion for solving real-world problems through software.

Through coursework and personal projects I have gained hands-on experience with Python, JavaScript, and cloud technologies. I thrive in collaborative, fast-paced environments and enjoy learning new tools quickly. I was drawn to {company} because of your reputation for innovation and the opportunity to contribute meaningfully from day one.

I would love the chance to bring my skills and energy to your team this summer. Thank you for considering my application — I look forward to the opportunity to speak further.

Sincerely,
{first_name} {last_name}
{email}
{phone}
""".strip()


def render_cover_letter(company: str, role: str) -> str:
    return COVER_LETTER_TEMPLATE.format(
        company=company,
        role=role,
        university=CONFIG["university"],
        grad_year=CONFIG["graduation_year"],
        first_name=CONFIG["first_name"],
        last_name=CONFIG["last_name"],
        email=CONFIG["email"],
        phone=CONFIG["phone"],
    )


@pytest.fixture(scope="session")
def config():
    return CONFIG


@pytest.fixture(scope="session")
def browser_context():
    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=False,           # Must be visible — helps avoid bot detection
            slow_mo=CONFIG["slow_mo"],
            args=["--start-maximized"],
        )
        context = browser.new_context(
            viewport={"width": 1440, "height": 900},
            user_agent=(
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            ),
        )
        yield context
        browser.close()
