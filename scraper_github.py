"""
scraper_github.py — SimplifyJobs Summer 2026 internship scraper.

Fetches the SimplifyJobs README from GitHub, parses the markdown table,
and inserts every open position into the jobs table with platform="simplify".
Closed positions (🔒) are counted but never saved.
Existing rows (matched by external_id = hash of company+role) are skipped.

Run:
    python scraper_github.py

Note: run `python migrate.py` once first to add 'simplify' to the platform
enum in PostgreSQL, or let the API server start once (init_db() does it).
"""

import hashlib
import re
import sys
from datetime import datetime, timezone

import requests
from dotenv import load_dotenv

load_dotenv()

from database.db import get_db_context, engine   # noqa: E402 (after load_dotenv)
from database.models import Job, Platform          # noqa: E402
from sqlalchemy import text                        # noqa: E402

README_URL = (
    "https://raw.githubusercontent.com/SimplifyJobs/"
    "Summer2026-Internships/dev/README.md"
)


# ── Schema guard ─────────────────────────────────────────────────────────────

def _ensure_simplify_enum() -> None:
    """
    Add 'simplify' to the PostgreSQL platform enum if it isn't there yet.
    Safe to call on every run — ALTER TYPE … IF NOT EXISTS is idempotent.
    """
    try:
        with engine.connect().execution_options(
            isolation_level="AUTOCOMMIT"
        ) as conn:
            conn.execute(
                text("ALTER TYPE platform ADD VALUE IF NOT EXISTS 'simplify'")
            )
    except Exception:
        pass   # SQLite fallback or value already present


# ── Helpers ──────────────────────────────────────────────────────────────────

def make_external_id(company: str, role: str) -> str:
    """Stable, short hash of company+role used as the deduplication key."""
    key = f"simplify::{company.lower().strip()}::{role.lower().strip()}"
    return "simplify_" + hashlib.md5(key.encode()).hexdigest()[:20]


def _extract_url(cell: str) -> str:
    """Pull the first HTTP URL from href="…" or a markdown link [text](url)."""
    m = re.search(r'href=["\']([^"\']+)["\']', cell)
    if m:
        return m.group(1)
    m = re.search(r'\[.*?\]\((https?://[^)]+)\)', cell)
    if m:
        return m.group(1)
    return ""


def _clean_text(cell: str) -> str:
    """
    Strip markdown and HTML formatting from a table cell, return plain text.

    Handles:
      **[Company Name](url)**  →  Company Name
      <a href="…"><img …></a>  →  (empty — no text nodes)
      <br> / <br/>             →  replaced before calling this function
    """
    # [text](url) → text  (markdown links)
    cell = re.sub(r'\[([^\]]*)\]\([^)]*\)', r'\1', cell)
    # Strip any remaining HTML tags
    cell = re.sub(r'<[^>]+>', '', cell)
    # Strip bold/italic markers
    cell = re.sub(r'\*+', '', cell)
    # Normalise whitespace
    return ' '.join(cell.split())


def _is_closed(cell: str) -> bool:
    return '🔒' in cell


# ── Fetch ─────────────────────────────────────────────────────────────────────

def fetch_readme(url: str) -> str:
    resp = requests.get(url, timeout=30)
    resp.raise_for_status()
    return resp.text


# ── Parse ─────────────────────────────────────────────────────────────────────

def parse_jobs(markdown: str) -> tuple[list[dict], int, int]:
    """
    Walk every line of the markdown, find the internship table, and return:
      (open_jobs, total_rows, closed_rows)

    Table columns (0-indexed after splitting on |):
      0 Company | 1 Role | 2 Location | … | -2 Application Link | -1 Date Posted

    The location field may span extra columns when it contains a literal '|',
    so we always anchor the link and date columns from the right.

    Continuation rows use '↳' in the Company cell — we inherit the last company.
    """
    open_jobs: list[dict] = []
    total_rows  = 0
    closed_rows = 0
    current_company = ""
    in_table    = False
    header_done = False

    for raw_line in markdown.splitlines():
        line = raw_line.strip()

        if not line.startswith('|'):
            if in_table:
                break      # first non-pipe line after table = table ended
            continue

        in_table = True

        # Separator row: | --- | :---: | …
        if re.match(r'^\|[\s\-:|]+\|$', line):
            header_done = True
            continue

        # The very first pipe-row before the separator is the header
        if not header_done:
            continue

        # Split and trim boundary empty strings produced by leading/trailing |
        parts = [p.strip() for p in line.split('|')]
        cols  = parts[1:-1]           # e.g. ['Company', 'Role', 'Loc', 'Link', 'Date']

        if len(cols) < 4:
            continue                  # malformed / continuation-only row

        company_cell  = cols[0]
        role_cell     = cols[1]
        link_cell     = cols[-2]      # second-to-last (anchor from right)
        date_cell     = cols[-1]
        # Everything between role and link is location (handles embedded '|')
        location_cell = ' | '.join(cols[2:-2]) if len(cols) > 4 else (cols[2] if len(cols) > 2 else '')

        total_rows += 1

        # Count and skip closed positions
        if _is_closed(link_cell):
            closed_rows += 1
            # Still update current_company so ↳ rows that follow work correctly
            if company_cell and company_cell not in ('↳', ''):
                c = _clean_text(company_cell)
                if c:
                    current_company = c
            continue

        # Resolve company — continuation rows inherit the previous company
        if company_cell in ('↳', '') or not company_cell:
            company = current_company
        else:
            company = _clean_text(company_cell)
            if company:
                current_company = company

        if not company:
            continue

        role     = _clean_text(role_cell)
        # Replace HTML line-break variants before cleaning
        location = _clean_text(
            location_cell.replace('<br>', ', ').replace('<br/>', ', ').replace('<br />', ', ')
        )
        date     = _clean_text(date_cell)
        url      = _extract_url(link_cell)

        open_jobs.append({
            'company':  company,
            'role':     role,
            'location': location,
            'url':      url,
            'date':     date,
        })

    return open_jobs, total_rows, closed_rows


# ── Save ──────────────────────────────────────────────────────────────────────

def save_jobs(open_jobs: list[dict]) -> tuple[int, int]:
    """
    Insert each open job if it doesn't already exist (keyed on external_id).
    Returns (new_saved, already_known).
    """
    new_saved     = 0
    already_known = 0

    with get_db_context() as db:
        for job in open_jobs:
            ext_id = make_external_id(job['company'], job['role'])

            if db.query(Job).filter(Job.external_id == ext_id).first():
                already_known += 1
                continue

            db.add(Job(
                external_id   = ext_id,
                title         = job['role'][:500],
                company       = job['company'][:500],
                platform      = Platform.simplify,
                url           = job['url'][:2000] if job['url'] else None,
                location      = job['location'][:255],
                status        = 'discovered',
                raw_metadata  = {'date_posted': job['date']},
                first_seen_at = datetime.now(timezone.utc),
                last_seen_at  = datetime.now(timezone.utc),
            ))
            new_saved += 1

    return new_saved, already_known


# ── Endpoint-callable entry point ─────────────────────────────────────────────

def discover_for_endpoint(keyword: str = "", location: str = "United States") -> int:
    """
    Called by POST /discover.  Fetches the Simplify README, optionally filters
    rows by keyword (matched against role title) and location (matched against
    location cell or accepted when 'remote' appears), then inserts new jobs.
    Returns the count of newly saved rows.
    """
    _ensure_simplify_enum()

    try:
        markdown = fetch_readme(README_URL)
    except Exception as exc:
        print(f"  [github] fetch failed: {exc}")
        return 0

    open_jobs, _, _ = parse_jobs(markdown)

    # Keyword filter — match against role title (case-insensitive substring)
    if keyword:
        kw = keyword.lower()
        open_jobs = [
            j for j in open_jobs
            if kw in j["role"].lower() or kw in j["company"].lower()
        ]

    # Location filter — skip if neither the job location nor "remote" match
    if location and location.lower() not in ("united states", "us", ""):
        loc = location.lower()
        open_jobs = [
            j for j in open_jobs
            if loc in j["location"].lower() or "remote" in j["location"].lower()
        ]

    new_saved, _ = save_jobs(open_jobs)
    print(f"  [github] {new_saved} new jobs saved (keyword={keyword!r})")
    return new_saved


# ── Main ──────────────────────────────────────────────────────────────────────

def run() -> None:
    # Ensure the DB enum has 'simplify' before we try to write rows
    _ensure_simplify_enum()

    print(f"📥  Fetching README …")
    print(f"    {README_URL}")
    try:
        markdown = fetch_readme(README_URL)
    except requests.RequestException as exc:
        print(f"❌  Fetch failed: {exc}", file=sys.stderr)
        sys.exit(1)

    print("🔍  Parsing markdown table …")
    open_jobs, total_rows, closed_rows = parse_jobs(markdown)
    open_count = len(open_jobs)

    print(f"    {total_rows} total rows  |  {open_count} open  |  {closed_rows} closed (🔒)")

    if not open_jobs:
        print("⚠️   No open positions found — nothing to save.")
        return

    print("💾  Saving to database …")
    new_saved, already_known = save_jobs(open_jobs)

    print()
    print("─" * 48)
    print(f"  Total rows parsed  : {total_rows}")
    print(f"  Open positions     : {open_count}")
    print(f"  Closed (🔒)        : {closed_rows}")
    print(f"  New saved          : {new_saved}")
    print(f"  Already known      : {already_known}")
    print("─" * 48)
    print("✅  Done.")


if __name__ == "__main__":
    run()
