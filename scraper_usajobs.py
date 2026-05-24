"""
scraper_usajobs.py — USAJobs discovery via the public REST API.

USAJobs exposes a free REST search endpoint that requires no paid API key
for basic searches.  The mandatory headers below are required by the API —
sending them without an Authorization-Key still works for public access;
omitting them returns a 403.

Run:
    python scraper_usajobs.py

API docs: https://developer.usajobs.gov/APIs/Search

Filters applied before saving:
  • PositionTitle must contain "intern" OR "student trainee" (case-insensitive)
  • ApplicationCloseDate must be in the future

Pay grade:
    USAJobs jobs have a federal pay grade (GS-5, GS-7, etc.) stored in
    LowGrade / HighGrade.  The scraper captures both and stores them in
    raw_metadata so the dashboard can display the grade range.
"""

from __future__ import annotations

import hashlib
import os
from datetime import datetime, timezone
from typing import Optional

import requests
from dotenv import load_dotenv

load_dotenv()

from database.db import get_db_context, engine   # noqa: E402
from database.models import Job, Platform, Candidate  # noqa: E402
from sqlalchemy import text                       # noqa: E402


# ── Config ─────────────────────────────────────────────────────────────────────

API_URL      = "https://data.usajobs.gov/api/Search"
CANDIDATE_ID = int(os.getenv("CANDIDATE_ID", "1"))

# The User-Agent must be a valid email — USAJobs uses it for rate-limit contact.
# Set USAJOBS_EMAIL in .env; falls back to a placeholder (no real email leaks).
_USER_AGENT = os.getenv("USAJOBS_EMAIL") or "applicant@example.com"

# Default search queries (used when running standalone).
# The /discover endpoint passes its own keyword instead.
DEFAULT_QUERIES: list[str] = [
    "software engineer intern",
    "IT intern",
    "computer science student trainee",
    "data science intern",
    "cybersecurity intern",
]

RESULTS_PER_PAGE = 25   # USAJobs max per request for free access

# Title keywords that qualify a result as an internship/student-trainee posting
_INTERN_KEYWORDS = ("intern", "student trainee", "student volunteer", "pathways")


# ── Schema guard ───────────────────────────────────────────────────────────────

def _ensure_usajobs_enum() -> None:
    """Add 'usajobs' to the PostgreSQL platform enum if missing. Idempotent."""
    try:
        with engine.connect().execution_options(
            isolation_level="AUTOCOMMIT"
        ) as conn:
            conn.execute(
                text("ALTER TYPE platform ADD VALUE IF NOT EXISTS 'usajobs'")
            )
    except Exception:
        pass   # value already present or non-PostgreSQL environment


# ── API helpers ────────────────────────────────────────────────────────────────

def _api_headers() -> dict[str, str]:
    """
    Return the mandatory headers for the USAJobs API.
    The Authorization-Key is optional for public access — sending an empty
    string is accepted.  Sending no Authorization-Key header at all returns 403.
    """
    return {
        "Host":              "data.usajobs.gov",
        "User-Agent":        _USER_AGENT,
        "Authorization-Key": os.getenv("USAJOBS_API_KEY", ""),
    }


def _search_api(keyword: str, page: int = 1) -> dict:
    """
    Call the USAJobs Search API for one keyword + page.
    Returns the parsed JSON response dict, or {} on error.
    """
    params: dict = {
        "Keyword":        keyword,
        "ResultsPerPage": RESULTS_PER_PAGE,
        "WhoMayApply":    "All",
        "Page":           page,
    }
    try:
        resp = requests.get(
            API_URL,
            headers=_api_headers(),
            params=params,
            timeout=20,
        )
        if resp.status_code == 403:
            print(f"   ⚠️  USAJobs API returned 403 — check User-Agent / Authorization-Key headers")
            return {}
        resp.raise_for_status()
        return resp.json()
    except Exception as e:
        print(f"   ⚠️  USAJobs API error (keyword={keyword!r}, page={page}): {e}")
        return {}


# ── JSON parsing ───────────────────────────────────────────────────────────────

def _parse_items(data: dict) -> list[dict]:
    """
    Extract raw job dicts from the USAJobs API response.
    Returns a flat list — one dict per SearchResultItem.
    """
    try:
        return data["SearchResult"]["SearchResultItems"]
    except (KeyError, TypeError):
        return []


def _total_count(data: dict) -> int:
    """Return the TotalJobs count reported by the API (for logging)."""
    try:
        return int(data["SearchResult"]["SearchResultCountAll"])
    except (KeyError, TypeError, ValueError):
        return 0


def _extract_job(item: dict) -> Optional[dict]:
    """
    Parse a single SearchResultItem into a flat job dict.
    Returns None if required fields are missing.

    Field paths:
        .MatchedObjectDescriptor.PositionTitle
        .MatchedObjectDescriptor.OrganizationName
        .MatchedObjectDescriptor.PositionLocationDisplay
        .MatchedObjectDescriptor.ApplicationCloseDate
        .MatchedObjectDescriptor.UserArea.Details.LowGrade
        .MatchedObjectDescriptor.UserArea.Details.HighGrade
        .MatchedObjectDescriptor.ApplyURI[0]
        .MatchedObjectId   (unique posting ID for external_id)
    """
    try:
        desc = item["MatchedObjectDescriptor"]
    except (KeyError, TypeError):
        return None

    title    = (desc.get("PositionTitle") or "").strip()
    company  = (desc.get("OrganizationName") or "").strip()
    location = (desc.get("PositionLocationDisplay") or "").strip()
    close_dt = (desc.get("ApplicationCloseDate") or "").strip()

    # Apply URI — list; take first entry
    apply_uris = desc.get("ApplyURI") or []
    url = apply_uris[0].strip() if apply_uris else ""

    # Pay grade (GS-5, GS-7, etc.)
    details   = (desc.get("UserArea") or {}).get("Details") or {}
    low_grade = (details.get("LowGrade")  or "").strip()
    high_grade= (details.get("HighGrade") or "").strip()

    # Unique posting ID
    posting_id = str(item.get("MatchedObjectId") or "").strip()

    if not title or not posting_id:
        return None

    return {
        "title":      title,
        "company":    company,
        "location":   location,
        "close_date": close_dt,
        "url":        url,
        "low_grade":  low_grade,
        "high_grade": high_grade,
        "posting_id": posting_id,
    }


# ── Filters ────────────────────────────────────────────────────────────────────

def _is_internship(job: dict) -> bool:
    """
    Return True if the title marks this as an internship / student-trainee role.
    Check is case-insensitive.
    """
    title_lower = job["title"].lower()
    return any(kw in title_lower for kw in _INTERN_KEYWORDS)


def _is_open(job: dict) -> bool:
    """
    Return True if ApplicationCloseDate is in the future (UTC).
    Jobs with no close date are kept — some USAJobs postings are open-ended.
    """
    raw = job.get("close_date", "")
    if not raw:
        return True
    try:
        # USAJobs format: "2026-04-15T00:00:00.0000000"
        close = datetime.fromisoformat(raw.replace("Z", "+00:00").split(".")[0])
        if close.tzinfo is None:
            close = close.replace(tzinfo=timezone.utc)
        return close > datetime.now(timezone.utc)
    except Exception:
        return True   # unparseable → keep it


# ── External ID ────────────────────────────────────────────────────────────────

def _make_external_id(posting_id: str) -> str:
    """Use the USAJobs MatchedObjectId directly — it is already unique."""
    return f"usajobs_{posting_id}"


# ── DB save ────────────────────────────────────────────────────────────────────

def _save_new_jobs(new_jobs: list[dict]) -> int:
    """
    Batch-insert jobs that passed the new/known split.
    Returns the number actually saved.
    """
    saved = 0
    with get_db_context() as db:
        for job in new_jobs:
            ext_id = _make_external_id(job["posting_id"])
            if db.query(Job).filter(Job.external_id == ext_id).first():
                continue   # concurrent-run guard
            # Build pay grade label e.g. "GS-05/07" or "GS-07"
            grade_label = ""
            if job["low_grade"] and job["high_grade"] and job["low_grade"] != job["high_grade"]:
                grade_label = f"GS-{job['low_grade'].zfill(2)}/{job['high_grade'].zfill(2)}"
            elif job["low_grade"]:
                grade_label = f"GS-{job['low_grade'].zfill(2)}"

            db.add(Job(
                external_id   = ext_id,
                title         = job["title"][:500],
                company       = job["company"][:500],
                platform      = Platform.usajobs,
                url           = job["url"][:2000],
                location      = job["location"][:255],
                status        = "discovered",
                raw_metadata  = {
                    "close_date":  job["close_date"],
                    "pay_grade":   grade_label,
                    "posting_id":  job["posting_id"],
                },
                first_seen_at = datetime.now(timezone.utc),
                last_seen_at  = datetime.now(timezone.utc),
            ))
            saved += 1
    return saved


# ── Core search + filter + save ────────────────────────────────────────────────

def search_and_save(keyword: str) -> tuple[int, int, int, int]:
    """
    Run a single-keyword USAJobs search:
      1. Fetch up to RESULTS_PER_PAGE results from the API
      2. Parse every SearchResultItem
      3. Filter to internships with future close dates
      4. Split into new vs already-known
      5. Save the new ones

    Returns (total_returned, intern_count, new_saved, already_known).
    """
    data = _search_api(keyword)
    if not data:
        return 0, 0, 0, 0

    total_returned = _total_count(data)
    raw_items      = _parse_items(data)

    # Parse all items
    parsed: list[dict] = []
    for item in raw_items:
        job = _extract_job(item)
        if job:
            parsed.append(job)

    # Filter: internship title + open posting
    internships = [j for j in parsed if _is_internship(j) and _is_open(j)]
    intern_count = len(internships)

    # Split new vs already-known
    new_jobs: list[dict] = []
    already_known        = 0
    with get_db_context() as db:
        for job in internships:
            ext_id = _make_external_id(job["posting_id"])
            if db.query(Job).filter(Job.external_id == ext_id).first():
                already_known += 1
            else:
                new_jobs.append(job)

    saved = _save_new_jobs(new_jobs)
    return total_returned, intern_count, saved, already_known


# ── Endpoint-callable entry point ──────────────────────────────────────────────

def discover_for_endpoint(keyword: str, location: str = "United States") -> int:
    """
    Single-keyword USAJobs search via the REST API.
    Returns count of new jobs saved.
    Called from POST /discover and GET /discover/stream.

    `location` is accepted for API consistency but USAJobs filtering is done
    server-side via the Keyword param — we don't restrict by geography so that
    remote and nationwide postings are all captured.
    """
    _ensure_usajobs_enum()

    total, interned, saved, known = search_and_save(keyword)
    print(
        f"  [usajobs] keyword={keyword!r}  "
        f"returned={total}  filtered={interned}  "
        f"new={saved}  known={known}"
    )
    return saved


# ── Entry point (standalone run) ───────────────────────────────────────────────

def run() -> None:
    _ensure_usajobs_enum()

    # Load candidate's search_queries from DB; fall back to DEFAULT_QUERIES
    queries = DEFAULT_QUERIES
    with get_db_context() as db:
        candidate = db.query(Candidate).filter(Candidate.id == CANDIDATE_ID).first()
        if candidate:
            print(f"👤  {candidate.first_name} {candidate.last_name}")
            if candidate.search_queries:
                queries = candidate.search_queries
        else:
            print(f"⚠️  Candidate {CANDIDATE_ID} not found — using default queries")

    print(f"🔍  {len(queries)} queries: {queries}\n")

    grand_total    = 0
    grand_interned = 0
    grand_saved    = 0
    grand_known    = 0

    for query in queries:
        print(f"🔎  '{query}'")
        total, interned, saved, known = search_and_save(query)
        print(
            f"    {total:>3} returned  │  "
            f"{interned:>3} internships  │  "
            f"{saved:>3} new saved  │  "
            f"{known:>3} already known"
        )
        grand_total    += total
        grand_interned += interned
        grand_saved    += saved
        grand_known    += known

    print()
    print("━" * 60)
    print(
        f"  USAJobs Discovery\n"
        f"  {grand_total:>4} results returned\n"
        f"  {grand_interned:>4} internships / student trainee roles\n"
        f"  {grand_saved:>4} new saved\n"
        f"  {grand_known:>4} already known"
    )
    print("━" * 60)


if __name__ == "__main__":
    run()
