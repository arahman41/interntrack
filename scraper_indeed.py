"""
scraper_indeed.py — Indeed job discovery via the Indeed MCP API.

Reads search_queries from the candidate's DB record, searches Indeed for
each query, and saves every new job to the jobs table with status="discovered".
No applications are submitted.

Run: python scraper_indeed.py

If your DB already exists, you may need to run this once to add the new enum
value and column before the script works:
    ALTER TYPE platform ADD VALUE 'indeed';
    ALTER TABLE jobs ADD COLUMN IF NOT EXISTS status VARCHAR(50) DEFAULT 'discovered';
"""

import asyncio
import os
import re
from datetime import datetime, timezone

from dotenv import load_dotenv
from mcp import ClientSession
from mcp.client.sse import sse_client

from database.db import get_db_context
from database.models import Candidate, Job, Platform

load_dotenv()

INDEED_MCP_URL = os.getenv("INDEED_MCP_URL", "https://mcp.indeed.com/sse")
CANDIDATE_ID   = int(os.getenv("CANDIDATE_ID", "1"))
LOCATION       = os.getenv("INDEED_LOCATION", "United States")
COUNTRY_CODE   = os.getenv("INDEED_COUNTRY_CODE", "US")
JOB_TYPE       = os.getenv("INDEED_JOB_TYPE", "internship")   # narrows results


# ── Indeed URL helpers ──────────────────────────────────────────────────────

def job_url(job_id: str) -> str:
    return f"https://www.indeed.com/viewjob?jk={job_id}"


def extract_job_id(url: str) -> str | None:
    """Pull the jk= param out of any Indeed URL."""
    m = re.search(r"jk=([a-f0-9]+)", url or "")
    return m.group(1) if m else None


# ── Response parser ─────────────────────────────────────────────────────────

def parse_jobs(raw_text: str) -> list[dict]:
    """
    Extract job records from the markdown text returned by the Indeed MCP
    search_jobs tool.  Indeed job links look like:
        https://www.indeed.com/viewjob?jk=JOBID
    or appear inside apply-link markdown:
        [Apply](https://www.indeed.com/applystart?jk=JOBID&...)

    We collect every unique jk= value and pair it with the nearest title /
    company / location text we can find in the surrounding block.
    """
    jobs: list[dict] = []
    seen: set[str] = set()

    # Split into rough "blocks" around each job link
    # A block starts at a heading (##) or a bold title pattern
    blocks = re.split(r"\n(?=##|\*\*\d|\d+\.\s)", raw_text)

    for block in blocks:
        # Find all Indeed job IDs in this block
        jk_matches = re.findall(r"jk=([a-f0-9]+)", block)
        if not jk_matches:
            continue

        job_id = jk_matches[0]
        if job_id in seen:
            continue
        seen.add(job_id)

        # Title: first heading or bold phrase
        title_m = re.search(
            r"(?:^#{1,3}\s*|^\*\*|^\d+\.\s+\*?\*?)(.+?)(?:\*\*|$)", block, re.MULTILINE
        )
        title = title_m.group(1).strip(" *#") if title_m else "Unknown Title"

        # Company: look for "at <Company>" or "**Company:**" or a line after the title
        company_m = re.search(
            r"(?:Company[:\s]+|at\s+|\|\s*)([A-Z][^\n|*]+?)(?:\s*\||\s*\n|\s*$)",
            block,
        )
        company = company_m.group(1).strip() if company_m else "Unknown Company"

        # Location: anything that looks like a city/state or "Remote"
        loc_m = re.search(
            r"(?:Location[:\s]+|\|\s*)([A-Za-z ,]+(?:Remote|[A-Z]{2})[^\n|]*)",
            block,
        )
        location = loc_m.group(1).strip() if loc_m else ""

        # Description: remaining text after stripping links
        description = re.sub(r"\[.*?\]\(.*?\)", "", block).strip()

        jobs.append(
            {
                "job_id":      job_id,
                "title":       title,
                "company":     company,
                "location":    location,
                "url":         job_url(job_id),
                "description": description,
            }
        )

    return jobs


# ── Database helpers ────────────────────────────────────────────────────────

def insert_if_new(db, job_data: dict) -> tuple[Job | None, bool]:
    """
    Insert the job only if it doesn't already exist (keyed on external_id).
    Existing jobs are skipped entirely — nothing is overwritten.
    Returns (job, was_created).
    """
    external_id = str(job_data.get("job_id") or job_data.get("external_id") or "")
    if not external_id:
        return None, False

    existing = db.query(Job).filter(Job.external_id == external_id).first()
    if existing:
        return existing, False   # skip — never overwrite

    job = Job(
        external_id  = external_id,
        title        = job_data.get("title", "Unknown Title")[:500],
        company      = job_data.get("company", "Unknown Company")[:500],
        platform     = Platform.indeed,
        url          = job_data.get("url", ""),
        location     = job_data.get("location", "")[:255],
        description  = job_data.get("description", ""),
        status       = "discovered",
        raw_metadata = {k: v for k, v in job_data.items()},
        first_seen_at = datetime.now(timezone.utc),
        last_seen_at  = datetime.now(timezone.utc),
    )
    db.add(job)
    return job, True


# ── MCP search ──────────────────────────────────────────────────────────────

async def search_jobs_mcp(
    session: ClientSession, query: str, location: str, country_code: str
) -> list[dict]:
    """Call the Indeed MCP search_jobs tool and return parsed job dicts."""
    result = await session.call_tool(
        "search_jobs",
        arguments={
            "search":       query,
            "location":     location,
            "country_code": country_code,
            "job_type":     JOB_TYPE,
        },
    )

    raw_text = ""
    for item in result.content:
        if hasattr(item, "text"):
            raw_text += item.text + "\n"

    return parse_jobs(raw_text)


# ── Main ────────────────────────────────────────────────────────────────────

async def run():
    # Load candidate and their search queries from the database
    with get_db_context() as db:
        candidate = db.query(Candidate).filter(Candidate.id == CANDIDATE_ID).first()
        if not candidate:
            print(f"❌ Candidate {CANDIDATE_ID} not found. Run setup_candidate.py first.")
            return
        queries: list[str] = candidate.search_queries or []
        print(f"👤  {candidate.first_name} {candidate.last_name}")
        print(f"🔍  {len(queries)} search queries: {queries}\n")

    if not queries:
        print("⚠️  No search_queries on this candidate profile.")
        return

    total_found = 0
    total_new   = 0

    async with sse_client(INDEED_MCP_URL) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()

            for query in queries:
                print(f"🔎  '{query}'")
                try:
                    jobs = await search_jobs_mcp(session, query, LOCATION, COUNTRY_CODE)
                except Exception as exc:
                    print(f"    ⚠️  MCP call failed: {exc}")
                    continue

                total_found += len(jobs)

                with get_db_context() as db:
                    new_count = 0
                    for job_data in jobs:
                        _, created = insert_if_new(db, job_data)
                        if created:
                            new_count += 1

                total_new += new_count
                print(f"    {len(jobs)} found  |  {new_count} new saved\n")

    print(f"✅  Done — {total_found} total results, {total_new} new jobs saved to DB.")


# ── Endpoint-callable entry point ─────────────────────────────────────────────

async def _discover_async(keyword: str, location: str) -> int:
    """
    Single-keyword Indeed search via MCP.  Returns count of new jobs saved.
    Separated from run() so it can be awaited independently.
    """
    new_count = 0
    async with sse_client(INDEED_MCP_URL) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            try:
                jobs = await search_jobs_mcp(session, keyword, location, COUNTRY_CODE)
            except Exception as exc:
                print(f"  [indeed] MCP call failed: {exc}")
                return 0

            with get_db_context() as db:
                for job_data in jobs:
                    _, created = insert_if_new(db, job_data)
                    if created:
                        new_count += 1

    print(f"  [indeed] {new_count} new jobs saved (keyword={keyword!r})")
    return new_count


def discover_for_endpoint(keyword: str, location: str = "United States") -> int:
    """
    Sync wrapper around _discover_async — safe to call from a FastAPI sync
    endpoint because FastAPI runs sync handlers in a thread-pool worker where
    no event loop is active, so asyncio.run() can create one freely.
    """
    return asyncio.run(_discover_async(keyword, location))


if __name__ == "__main__":
    asyncio.run(run())
