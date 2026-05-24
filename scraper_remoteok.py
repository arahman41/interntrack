"""
scraper_remoteok.py — Remote OK discovery via the public JSON API.

Remote OK exposes its full live job feed as a single unauthenticated
JSON endpoint.  No API key, no pagination — one request returns everything
(typically 200–400 jobs).  A User-Agent header is required; the CDN blocks
the default Python requests user-agent with a 403.

Run:
    python scraper_remoteok.py

API behaviour:
    • First element of the array is metadata — skip it.
    • Subsequent elements are job objects.
    • Tags are lowercase strings in a JSON array, e.g. ["python","react","aws"].
    • The `date` field is an ISO-8601 timestamp string.

Filter logic (OR):
    1. tags array overlaps with RELEVANT_TAGS (tech-stack match)
    2. position (title) contains "intern" or "junior" (level match)

When called from POST /discover the caller passes a keyword — this is used
as an additional OR filter on position title so the UI keyword search still
has meaning even though the feed is global.
"""

from __future__ import annotations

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

API_URL      = "https://remoteok.com/api"
CANDIDATE_ID = int(os.getenv("CANDIDATE_ID", "1"))

# Tags that qualify a Remote OK job as relevant for a SWE / data / QA intern
RELEVANT_TAGS: frozenset[str] = frozenset({
    "python", "fastapi", "react", "node", "typescript",
    "machine-learning", "ai", "backend", "qa", "testing",
    "devops", "aws", "postgresql",
})

# Title keywords that qualify a job regardless of tags
_LEVEL_KEYWORDS = ("intern", "junior")


# ── Schema guard ───────────────────────────────────────────────────────────────

def _ensure_remoteok_enum() -> None:
    """Add 'remoteok' to the PostgreSQL platform enum if missing. Idempotent."""
    try:
        with engine.connect().execution_options(
            isolation_level="AUTOCOMMIT"
        ) as conn:
            conn.execute(
                text("ALTER TYPE platform ADD VALUE IF NOT EXISTS 'remoteok'")
            )
    except Exception:
        pass   # value already present or non-PostgreSQL environment


# ── API fetch ──────────────────────────────────────────────────────────────────

def _fetch_feed() -> list[dict]:
    """
    Fetch the full Remote OK job feed.
    Returns a list of job dicts (metadata element already stripped).
    Returns [] on any error.
    """
    try:
        resp = requests.get(
            API_URL,
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, list) or len(data) < 2:
            print("   ⚠️  Unexpected Remote OK response shape")
            return []
        return data[1:]   # skip the metadata element at index 0
    except Exception as e:
        print(f"   ⚠️  Remote OK API error: {e}")
        return []


# ── Parsing ────────────────────────────────────────────────────────────────────

def _parse_job(raw: dict) -> Optional[dict]:
    """
    Extract fields from one Remote OK job object.
    Returns None if required fields are missing or malformed.
    """
    job_id   = str(raw.get("id") or "").strip()
    title    = (raw.get("position") or "").strip()
    company  = (raw.get("company")  or "").strip()
    location = (raw.get("location") or "Worldwide").strip()
    url      = (raw.get("url")      or "").strip()
    tags     = [t.lower().strip() for t in (raw.get("tags") or []) if t]
    date_raw = (raw.get("date")     or "").strip()

    if not job_id or not title:
        return None

    # Normalise URL — Remote OK sometimes returns a path without the host
    if url.startswith("/"):
        url = "https://remoteok.com" + url
    elif not url:
        url = f"https://remoteok.com/remote-jobs/{job_id}"

    return {
        "job_id":   job_id,
        "title":    title,
        "company":  company,
        "location": location,
        "url":      url,
        "tags":     tags,
        "date":     date_raw,
    }


# ── Filter ─────────────────────────────────────────────────────────────────────

def _is_relevant(job: dict, extra_keyword: str = "") -> bool:
    """
    Return True if the job passes at least one relevance criterion:
      1. tags overlap with RELEVANT_TAGS
      2. title contains "intern" or "junior"
      3. title contains the caller-supplied keyword (case-insensitive)
    """
    # Criterion 1 — tech-stack match via tags
    if RELEVANT_TAGS & set(job["tags"]):
        return True

    title_lower = job["title"].lower()

    # Criterion 2 — level keyword in title
    if any(kw in title_lower for kw in _LEVEL_KEYWORDS):
        return True

    # Criterion 3 — UI-supplied keyword in title (additive, not replacing above)
    if extra_keyword and extra_keyword.lower() in title_lower:
        return True

    return False


# ── External ID ────────────────────────────────────────────────────────────────

def _make_external_id(job_id: str) -> str:
    """Remote OK job IDs are already unique integers."""
    return f"remoteok_{job_id}"


# ── DB save ────────────────────────────────────────────────────────────────────

def _save_new_jobs(new_jobs: list[dict]) -> int:
    """
    Batch-insert jobs that passed the new/known split.
    Returns the count actually saved.
    """
    saved = 0
    with get_db_context() as db:
        for job in new_jobs:
            ext_id = _make_external_id(job["job_id"])
            if db.query(Job).filter(Job.external_id == ext_id).first():
                continue   # concurrent-run guard
            db.add(Job(
                external_id   = ext_id,
                title         = job["title"][:500],
                company       = job["company"][:500],
                platform      = Platform.remoteok,
                url           = job["url"][:2000],
                location      = job["location"][:255],
                status        = "discovered",
                raw_metadata  = {
                    "tags": job["tags"],
                    "date": job["date"],
                },
                first_seen_at = datetime.now(timezone.utc),
                last_seen_at  = datetime.now(timezone.utc),
            ))
            saved += 1
    return saved


# ── Core fetch + filter + save ─────────────────────────────────────────────────

def fetch_and_save(extra_keyword: str = "") -> tuple[int, int, int, int]:
    """
    Fetch the full Remote OK feed, apply relevance filters, and save new jobs.

    Returns (total_jobs, matched, new_saved, already_known).
    """
    raw_feed = _fetch_feed()
    total    = len(raw_feed)

    # Parse all items
    parsed: list[dict] = []
    for raw in raw_feed:
        job = _parse_job(raw)
        if job:
            parsed.append(job)

    # Apply relevance filter
    matched_jobs = [j for j in parsed if _is_relevant(j, extra_keyword)]
    matched      = len(matched_jobs)

    # Split new vs already-known
    new_jobs: list[dict] = []
    already_known        = 0
    with get_db_context() as db:
        for job in matched_jobs:
            ext_id = _make_external_id(job["job_id"])
            if db.query(Job).filter(Job.external_id == ext_id).first():
                already_known += 1
            else:
                new_jobs.append(job)

    saved = _save_new_jobs(new_jobs)
    return total, matched, saved, already_known


# ── Endpoint-callable entry point ──────────────────────────────────────────────

def discover_for_endpoint(keyword: str = "", location: str = "Remote") -> int:
    """
    Fetch the Remote OK feed and save relevant jobs.
    Returns count of new jobs saved.
    Called from POST /discover and GET /discover/stream.

    `keyword` is passed through as an extra title-filter on top of the
    fixed tag + level-keyword filter.  `location` is accepted for API
    signature compatibility but Remote OK is remote-only by definition.
    """
    _ensure_remoteok_enum()

    total, matched, saved, known = fetch_and_save(extra_keyword=keyword)
    print(
        f"  [remoteok] total={total}  matched={matched}  "
        f"new={saved}  known={known}"
        + (f"  keyword={keyword!r}" if keyword else "")
    )
    return saved


# ── Entry point (standalone run) ───────────────────────────────────────────────

def run() -> None:
    _ensure_remoteok_enum()

    # Optionally pick up candidate's skills to add as extra tag filters
    extra_keyword = ""
    with get_db_context() as db:
        candidate = db.query(Candidate).filter(Candidate.id == CANDIDATE_ID).first()
        if candidate:
            print(f"👤  {candidate.first_name} {candidate.last_name}")
        else:
            print(f"⚠️  Candidate {CANDIDATE_ID} not found")

    print(f"🔎  Fetching Remote OK feed…")
    total, matched, saved, known = fetch_and_save(extra_keyword)

    print()
    print("━" * 52)
    print(
        f"  Remote OK Discovery\n"
        f"  {total:>4} total jobs in feed\n"
        f"  {matched:>4} matched filters\n"
        f"  {saved:>4} new saved\n"
        f"  {known:>4} already known"
    )
    print("━" * 52)


if __name__ == "__main__":
    run()
