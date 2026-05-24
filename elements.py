"""
elements.py — Resilient element-finding for LinkedIn and Handshake.

Three-tier strategy per element:
  Tier 1: Semantic ARIA selectors (get_by_role, get_by_label)
  Tier 2: Fallback chain (data-attrs, text content, class names)
  Tier 3: Claude Vision — screenshot analysis when everything else fails

All element finders return the element or None. Never raise.
Failures are logged with a screenshot so you can debug later.
"""

import base64
import json
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

import requests
from playwright.sync_api import Page, Locator

# Where to save failure screenshots
SCREENSHOT_DIR = Path("debug_screenshots")
SCREENSHOT_DIR.mkdir(exist_ok=True)


# ══════════════════════════════════════════════════════════════════════════════
#  Core utilities
# ══════════════════════════════════════════════════════════════════════════════

def _save_screenshot(page: Page, label: str) -> str:
    """Save a screenshot and return the file path."""
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = SCREENSHOT_DIR / f"{label}_{ts}.png"
    try:
        page.screenshot(path=str(path), full_page=False)
        return str(path)
    except Exception:
        return ""


def _is_usable(el) -> bool:
    """Check element exists, is visible, and is not disabled."""
    try:
        return el is not None and el.is_visible() and el.is_enabled()
    except Exception:
        return False


def _try_strategies(strategies: list) -> Optional[Any]:
    """
    Run a list of callables in order.
    Return the first result that is a usable element.
    """
    for strategy in strategies:
        try:
            el = strategy()
            if _is_usable(el):
                return el
        except Exception:
            continue
    return None


# ══════════════════════════════════════════════════════════════════════════════
#  Tier 3 — Claude Vision fallback
# ══════════════════════════════════════════════════════════════════════════════

def _claude_vision_find(
    page: Page,
    description: str,
    api_key: str,
) -> Optional[dict]:
    """
    Take a screenshot and ask Claude to find an element by description.
    Returns {"x": int, "y": int, "selector": str, "text": str} or None.
    """
    if not api_key:
        return None

    try:
        screenshot_bytes = page.screenshot(full_page=False)
        b64 = base64.standard_b64encode(screenshot_bytes).decode("utf-8")

        prompt = f"""You are analyzing a screenshot of a web page (LinkedIn or Handshake job application).

Find the element matching this description: "{description}"

Respond ONLY with valid JSON in exactly this format, nothing else:
{{
  "found": true,
  "x": 450,
  "y": 320,
  "selector": "button[aria-label='Easy Apply']",
  "text": "Easy Apply",
  "confidence": 0.95
}}

If not found:
{{"found": false}}

Rules:
- x and y must be the CENTER coordinates of the element
- selector should be the most stable selector you can infer (prefer aria over class)
- confidence is 0.0 to 1.0
- Only return JSON, no explanation"""

        resp = requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            json={
                "model": "claude-opus-4-6",   # Use vision-capable model
                "max_tokens": 200,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "image",
                                "source": {
                                    "type": "base64",
                                    "media_type": "image/png",
                                    "data": b64,
                                },
                            },
                            {"type": "text", "text": prompt},
                        ],
                    }
                ],
            },
            timeout=25,
        )

        raw = resp.json()["content"][0]["text"].strip()
        # Strip any accidental markdown fences
        raw = raw.replace("```json", "").replace("```", "").strip()
        result = json.loads(raw)

        if result.get("found") and result.get("confidence", 0) >= 0.7:
            return result
        return None

    except Exception as e:
        print(f"   🔍 Vision API error: {e}")
        return None


def _click_by_vision(page: Page, description: str, api_key: str) -> bool:
    """Use Claude Vision to find and click an element. Returns True if clicked."""
    result = _claude_vision_find(page, description, api_key)
    if not result:
        return False
    try:
        # Try the suggested selector first
        if result.get("selector"):
            el = page.query_selector(result["selector"])
            if _is_usable(el):
                el.click()
                print(f"   👁️  Vision found '{description}' via selector")
                return True
        # Fall back to coordinates
        x, y = result.get("x"), result.get("y")
        if x and y:
            page.mouse.click(x, y)
            print(f"   👁️  Vision found '{description}' at ({x},{y})")
            return True
    except Exception as e:
        print(f"   👁️  Vision click failed: {e}")
    return False


# ══════════════════════════════════════════════════════════════════════════════
#  LinkedIn element finders
# ══════════════════════════════════════════════════════════════════════════════

def linkedin_find_easy_apply_button(page: Page, api_key: str = "") -> Optional[Any]:
    """Find the Easy Apply button on a LinkedIn job detail page."""

    el = _try_strategies([
        # Tier 1 — Semantic
        lambda: page.get_by_role("button", name="Easy Apply").first,
        lambda: page.get_by_role("button", name="Apply").first,

        # Tier 2 — Stable attributes
        lambda: page.query_selector("button[aria-label*='Easy Apply']"),
        lambda: page.query_selector("button[data-control-name*='jobdetails_topcard_inapply']"),
        lambda: page.query_selector(".jobs-apply-button--top-card"),
        lambda: page.query_selector("button.jobs-apply-button"),

        # Tier 2 — Text content matching
        lambda: _find_button_by_text(page, "easy apply"),
        lambda: _find_button_by_text(page, "apply now"),
    ])

    if el:
        return el

    # Tier 3 — Claude Vision
    print("   🔍 Falling back to Vision for Easy Apply button…")
    _path = _save_screenshot(page, "linkedin_no_easy_apply")
    result = _claude_vision_find(page, "Easy Apply or Quick Apply button", api_key)
    if result and result.get("selector"):
        try:
            return page.query_selector(result["selector"])
        except Exception:
            pass
    return None


def linkedin_find_submit_button(page: Page, api_key: str = "") -> Optional[Any]:
    """Find Submit / Review / Next in the Easy Apply modal."""

    # Check submit first
    for label in ["Submit application", "Submit"]:
        el = _try_strategies([
            lambda l=label: page.get_by_role("button", name=l).first,
            lambda l=label: page.query_selector(f"button[aria-label*='{l}']"),
        ])
        if el:
            return ("submit", el)

    # Then review
    el = _try_strategies([
        lambda: page.get_by_role("button", name="Review").first,
        lambda: page.query_selector("button[aria-label*='Review']"),
    ])
    if el:
        return ("review", el)

    # Then next
    for label in ["Next", "Continue"]:
        el = _try_strategies([
            lambda l=label: page.get_by_role("button", name=l).first,
            lambda l=label: page.query_selector(f"button[aria-label*='{l}']"),
        ])
        if el:
            return ("next", el)

    # Vision fallback
    print("   🔍 Falling back to Vision for modal button…")
    _save_screenshot(page, "linkedin_modal_stuck")
    result = _claude_vision_find(
        page,
        "Submit application, Review, or Next button inside the job application modal",
        api_key,
    )
    if result and result.get("text"):
        text = result["text"].lower()
        kind = "submit" if "submit" in text else "review" if "review" in text else "next"
        try:
            if result.get("selector"):
                el = page.query_selector(result["selector"])
                if _is_usable(el):
                    return (kind, el)
            confidence = result.get("confidence", 0)
            if result.get("x") and result.get("y") and confidence >= _COORD_CLICK_MIN_CONFIDENCE:
                return (kind, _CoordClickable(page, result["x"], result["y"], confidence))
            elif result.get("x") and result.get("y"):
                print(f"   👁️  Vision confidence {confidence:.2f} below threshold — skipping coord click")
        except Exception:
            pass
    return (None, None)


def linkedin_find_cover_letter_field(page: Page, api_key: str = "") -> Optional[Any]:
    """Find cover letter textarea inside the Easy Apply modal."""

    el = _try_strategies([
        # Tier 1
        lambda: page.get_by_label("Cover letter", exact=False).first,
        lambda: page.get_by_placeholder("cover letter", exact=False).first,

        # Tier 2
        lambda: page.query_selector("textarea[id*='cover']"),
        lambda: page.query_selector("textarea[name*='cover']"),
        lambda: page.query_selector("textarea[aria-label*='cover']"),
        lambda: page.query_selector(".jobs-easy-apply-form-section textarea"),
        lambda: page.query_selector("textarea"),   # last resort — any textarea
    ])

    if el:
        return el

    print("   🔍 Falling back to Vision for cover letter field…")
    _save_screenshot(page, "linkedin_no_cl_field")
    result = _claude_vision_find(page, "cover letter text input area or textarea", api_key)
    if result and result.get("selector"):
        try:
            return page.query_selector(result["selector"])
        except Exception:
            pass
    return None


def linkedin_find_form_field(page: Page, label: str, api_key: str = "") -> Optional[Any]:
    """Find a named input field in the Easy Apply modal by its label."""

    el = _try_strategies([
        lambda: page.get_by_label(label, exact=True).first,
        lambda: page.get_by_label(label, exact=False).first,
        lambda: page.get_by_placeholder(label, exact=False).first,
    ])

    if el:
        return el

    # Vision fallback for unusual fields
    result = _claude_vision_find(page, f"input field labelled '{label}'", api_key)
    if result and result.get("selector"):
        try:
            return page.query_selector(result["selector"])
        except Exception:
            pass
    return None


def linkedin_find_file_upload(page: Page) -> Optional[Any]:
    """Find the resume file upload input."""
    return _try_strategies([
        lambda: page.query_selector("input[type='file'][accept*='pdf']"),
        lambda: page.query_selector("input[type='file'][accept*='.doc']"),
        lambda: page.query_selector("input[type='file']"),
        lambda: page.get_by_label("Upload resume", exact=False).first,
        lambda: page.get_by_label("Resume", exact=False).first,
    ])


def linkedin_find_job_description(page: Page) -> str:
    """Extract job description text from the detail pane."""
    el = _try_strategies([
        lambda: page.query_selector(".jobs-description__content"),
        lambda: page.query_selector(".jobs-box__html-content"),
        lambda: page.query_selector("[class*='description__text']"),
        lambda: page.query_selector("article.jobs-description"),
        lambda: page.get_by_role("region", name="Job description").first,
    ])
    try:
        return el.inner_text().strip()[:2500] if el else ""
    except Exception:
        return ""


def linkedin_find_dismiss_button(page: Page) -> Optional[Any]:
    """Find the X / Dismiss button on the Easy Apply modal."""
    return _try_strategies([
        lambda: page.get_by_role("button", name="Dismiss").first,
        lambda: page.get_by_label("Dismiss", exact=False).first,
        lambda: page.query_selector("button[aria-label='Dismiss']"),
        lambda: page.query_selector("button[data-test-modal-close-btn]"),
        lambda: _find_button_by_text(page, "dismiss"),
    ])


# ══════════════════════════════════════════════════════════════════════════════
#  Handshake element finders
# ══════════════════════════════════════════════════════════════════════════════

def handshake_find_apply_button(page: Page, api_key: str = "") -> Optional[Any]:
    """Find the native Apply button on a Handshake job page."""

    el = _try_strategies([
        # Tier 1
        lambda: page.get_by_role("button", name="Apply").first,
        lambda: page.get_by_role("button", name="Apply Now").first,

        # Tier 2
        lambda: page.query_selector("button[data-hook='apply-button']"),
        lambda: page.query_selector("button[data-bind*='apply']"),
        lambda: page.query_selector("[class*='apply-button']:not([class*='external'])"),
        lambda: _find_button_by_text(page, "apply now"),
        lambda: _find_button_by_text(page, "apply"),
    ])

    if el:
        return el

    print("   🔍 Falling back to Vision for Handshake Apply button…")
    _save_screenshot(page, "handshake_no_apply")
    result = _claude_vision_find(page, "Apply or Apply Now button (not Apply Externally)", api_key)
    if result and result.get("selector"):
        try:
            return page.query_selector(result["selector"])
        except Exception:
            pass
    return None


def handshake_is_external_apply(page: Page) -> bool:
    """
    Returns True if the job requires external application.
    Checks for 'Apply Externally' buttons or external URL indicators.
    """
    external_indicators = _try_strategies([
        lambda: page.query_selector("button:has-text('Apply Externally')"),
        lambda: page.query_selector("a[href*='external']"),
        lambda: page.query_selector("[data-hook='external-apply']"),
        lambda: page.get_by_role("link", name="Apply on company site").first,
        lambda: page.get_by_text("Apply Externally", exact=False).first,
    ])

    # Also check if the Apply button is actually an <a> tag pointing externally
    try:
        apply_link = page.query_selector("a:has-text('Apply')")
        if apply_link:
            href = apply_link.get_attribute("href") or ""
            if href.startswith("http") and "joinhandshake.com" not in href:
                return True
    except Exception:
        pass

    return external_indicators is not None


def handshake_find_submit_button(page: Page, api_key: str = "") -> Optional[tuple]:
    """Find Submit / Next / Continue in the Handshake apply modal."""

    for label in ["Submit Application", "Submit"]:
        el = _try_strategies([
            lambda l=label: page.get_by_role("button", name=l).first,
            lambda l=label: page.query_selector(f"button[type='submit']:has-text('{l}')"),
        ])
        if el:
            return ("submit", el)

    for label in ["Next", "Continue"]:
        el = _try_strategies([
            lambda l=label: page.get_by_role("button", name=l).first,
        ])
        if el:
            return ("next", el)

    # Vision
    print("   🔍 Falling back to Vision for Handshake modal button…")
    _save_screenshot(page, "handshake_modal_stuck")
    result = _claude_vision_find(
        page, "Submit Application, Next, or Continue button", api_key
    )
    if result and result.get("text"):
        text = result["text"].lower()
        kind = "submit" if "submit" in text else "next"
        confidence = result.get("confidence", 0)
        try:
            if result.get("x") and result.get("y") and confidence >= _COORD_CLICK_MIN_CONFIDENCE:
                return (kind, _CoordClickable(page, result["x"], result["y"], confidence))
            elif result.get("x") and result.get("y"):
                print(f"   👁️  Vision confidence {confidence:.2f} below threshold — skipping coord click")
        except Exception:
            pass
    return (None, None)


def handshake_find_cover_letter_field(page: Page, api_key: str = "") -> Optional[Any]:
    """Find cover letter textarea in the Handshake application form."""

    el = _try_strategies([
        lambda: page.get_by_label("Cover Letter", exact=False).first,
        lambda: page.get_by_placeholder("cover letter", exact=False).first,
        lambda: page.query_selector("textarea[name*='cover']"),
        lambda: page.query_selector("textarea[id*='cover']"),
        lambda: page.query_selector("textarea[placeholder*='cover']"),
        lambda: page.query_selector("textarea"),
    ])

    if el:
        return el

    print("   🔍 Falling back to Vision for Handshake cover letter…")
    result = _claude_vision_find(page, "cover letter text area", api_key)
    if result and result.get("selector"):
        try:
            return page.query_selector(result["selector"])
        except Exception:
            pass
    return None


def handshake_find_file_upload(page: Page) -> Optional[Any]:
    """Find resume upload input on Handshake."""
    return _try_strategies([
        lambda: page.query_selector("input[type='file'][accept*='pdf']"),
        lambda: page.query_selector("input[type='file']"),
        lambda: page.get_by_label("Resume", exact=False).first,
        lambda: page.get_by_label("Upload", exact=False).first,
    ])


def handshake_find_job_description(page: Page) -> str:
    """Extract job description from a Handshake job page."""
    el = _try_strategies([
        lambda: page.query_selector(".job-description"),
        lambda: page.query_selector("[data-hook='job-description']"),
        lambda: page.query_selector("[class*='description']"),
        lambda: page.query_selector("section:has(h2:has-text('Description'))"),
        lambda: page.get_by_role("region", name="Description").first,
    ])
    try:
        return el.inner_text().strip()[:2500] if el else ""
    except Exception:
        return ""


def handshake_find_gpa_field(page: Page) -> Optional[Any]:
    """Find the GPA input on Handshake application forms."""
    return _try_strategies([
        lambda: page.get_by_label("GPA", exact=False).first,
        lambda: page.get_by_placeholder("GPA", exact=False).first,
        lambda: page.query_selector("input[name*='gpa']"),
        lambda: page.query_selector("input[id*='gpa']"),
        lambda: page.query_selector("input[placeholder*='GPA']"),
    ])


# ══════════════════════════════════════════════════════════════════════════════
#  Shared helpers
# ══════════════════════════════════════════════════════════════════════════════

def _find_button_by_text(page: Page, text: str) -> Optional[Any]:
    """Find a visible button whose text content contains the given string."""
    try:
        buttons = page.query_selector_all("button")
        for btn in buttons:
            try:
                if text.lower() in btn.inner_text().lower() and btn.is_visible():
                    return btn
            except Exception:
                continue
    except Exception:
        pass
    return None


def find_radio_yes(page: Page) -> list:
    """Return all visible Yes radio buttons on the current page."""
    results = []
    for strategy in [
        lambda: page.query_selector_all("input[type='radio'][value='Yes']"),
        lambda: page.query_selector_all("input[type='radio'][value='yes']"),
        lambda: page.query_selector_all("input[type='radio'][value='true']"),
    ]:
        try:
            els = strategy()
            visible = [e for e in els if _is_usable(e)]
            if visible:
                results.extend(visible)
                break
        except Exception:
            continue
    return results


def find_empty_number_inputs(page: Page) -> list:
    """Return all visible, empty number inputs."""
    try:
        inputs = page.query_selector_all("input[type='number']")
        return [i for i in inputs if _is_usable(i) and not i.input_value()]
    except Exception:
        return []


def find_unfilled_selects(page: Page) -> list:
    """Return all visible select dropdowns that have no selection."""
    try:
        selects = page.query_selector_all("select")
        result = []
        for sel in selects:
            try:
                if sel.is_visible():
                    opts = sel.query_selector_all("option")
                    if len(opts) > 1 and not sel.input_value():
                        result.append(sel)
            except Exception:
                continue
        return result
    except Exception:
        return []


# ══════════════════════════════════════════════════════════════════════════════
#  Coord-click wrapper (used when Vision returns coordinates only)
# ══════════════════════════════════════════════════════════════════════════════

_COORD_CLICK_MIN_CONFIDENCE = 0.85   # only use coordinate clicks above this threshold


class _CoordClickable:
    """
    Wraps x,y Vision coordinates to look like a Playwright element.

    Only constructed when Claude Vision returns confidence >= _COORD_CLICK_MIN_CONFIDENCE.
    Never used when SUBMIT_APPLICATIONS is False (dry-run guard in the caller).
    """
    def __init__(self, page: Page, x: int, y: int, confidence: float = 1.0):
        self._page      = page
        self._x         = x
        self._y         = y
        self._confidence = confidence

    def click(self):
        self._page.mouse.click(self._x, self._y)

    def is_visible(self):
        # Coordinates are always "visible" — the confidence gate happens at construction
        return True

    def is_enabled(self):
        return True
