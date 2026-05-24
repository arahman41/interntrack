"""
discover.py — Unified discovery pipeline for InternTrack.

Runs both scrapers (Indeed MCP + LinkedIn discovery), deduplicates results
by company+title, scores each unique job with enrich_and_score_job(), and
saves everything to the database.

Run: python discover.py

Summary printed at the end:
  X jobs found  |  Y new  |  Z already seen  |  avg score N/100
"""

import asyncio
import os
import sys
from datetime import datetime, timezone

from dotenv import load_dotenv
from playwright.sync_api import sync_playwright

import scraper_indeed
from ai_services import enrich_and_score_job, fetch_job_description
from conftest import PROFILE
from test_linkedin import login_linkedin
from database.db import get_db_context
from database.models import Job
from test_linkedin import discover_linkedin

load_dotenv()


# ── Step 1: Indeed MCP discovery ────────────────────────────────────────────

def run_indeed(profile: dict) -> None:
    """
    Run the Indeed MCP async scraper.  Results are written directly to the
    jobs table inside scraper_indeed.run(), so no return value is needed.
    """
    # Push candidate_id and queries into scraper_indeed's module-level constants
    # so it reads from the same profile dict rather than env alone.
    scraper_indeed.CANDIDATE_ID = profile["candidate_id"]
    asyncio.run(scraper_indeed.run())


# ── Step 2: LinkedIn discovery ───────────────────────────────────────────────

def run_linkedin(profile: dict, keyword: str) -> None:
    """
    Launch a Playwright browser, log in to LinkedIn, then run the discovery
    scroll loop for the given keyword.  Results are written directly to the
    jobs table inside discover_linkedin().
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
            login_linkedin(page, profile)
            total_seen, total_new = discover_linkedin(page, profile, keyword)
            print(f"   LinkedIn: {total_seen} found, {total_new} new saved")
        finally:
            browser.close()


# ── Step 3: Deduplicate + score ──────────────────────────────────────────────

def _load_unscored_jobs() -> list[dict]:
    """
    Return all discovered jobs that have not yet been scored, as plain dicts
    so the DB session can be closed before the (slow) API calls begin.
    """
    with get_db_context() as db:
        rows = (
            db.query(Job)
            .filter(Job.status == "discovered", Job.match_score.is_(None))
            .all()
        )
        return [
            {
                "id":          row.id,
                "title":       row.title,
                "company":     row.company,
                "description": row.description or "",
                "url":         row.url or "",
                "platform":    row.platform.value,
            }
            for row in rows
        ]


def _dedup_by_title_company(jobs: list[dict]) -> list[dict]:
    """
    Group by (title.lower(), company.lower()).  Within each group keep the
    entry with the longest description (most information to score against).
    Return one representative dict per unique group, with an added "all_ids"
    key listing every job ID in that group.
    """
    groups: dict[tuple[str, str], dict] = {}
    for job in jobs:
        key = (job["title"].lower().strip(), job["company"].lower().strip())
        if key not in groups:
            groups[key] = {**job, "all_ids": [job["id"]]}
        else:
            groups[key]["all_ids"].append(job["id"])
            # Prefer the entry with the richer description
            if len(job["description"]) > len(groups[key]["description"]):
                groups[key]["description"] = job["description"]
    return list(groups.values())


def score_jobs(profile: dict) -> tuple[int, list[int]]:
    """
    Score every unscored discovered job:
      1. Load unscored rows from DB, close session.
      2. Deduplicate in memory by (title, company).
      3. Call enrich_and_score_job() once per unique pair.
      4. Write match_score + enrichment metadata back in a single commit.

    Returns (count_scored, scores_list).
    """
    unscored = _load_unscored_jobs()
    if not unscored:
        print("   Nothing new to score.")
        return 0, []

    unique = _dedup_by_title_company(unscored)
    dupes  = len(unscored) - len(unique)
    if dupes:
        print(f"   Deduplicated {dupes} cross-platform duplicate(s)")
    print(f"   Scoring {len(unique)} unique job(s)...")

    # --- API calls (outside DB session) -------------------------------------
    score_map: dict[int, tuple[int, dict]] = {}   # job_id → (score, metadata)

    for i, job in enumerate(unique, 1):
        print(f"\n[{i}/{len(unique)}] {job['title']} @ {job['company']}")
        try:
            # Fetch description via Tavily if the scraper didn't capture one
            if not job["description"] and job.get("url"):
                print("   🔗 No description — fetching via Tavily...")
                fetched = fetch_job_description(job["url"])
                if fetched:
                    job["description"] = fetched
                    with get_db_context() as db:
                        for jid in job["all_ids"]:
                            row = db.query(Job).filter(Job.id == jid).first()
                            if row and not row.description:
                                row.description = fetched

            enriched = enrich_and_score_job(
                job["title"],
                job["company"],
                job["description"],
                profile,
            )
            meta = {
                "score_method":  enriched["score_method"],
                "jd_skills":     enriched["jd_skills"],
                "skill_gap":     enriched["skill_gap"],
                "company_intel": bool(enriched["company_intel"]),
            }
            for jid in job["all_ids"]:
                score_map[jid] = (enriched["score"], meta)
        except Exception as exc:
            print(f"   ⚠️  Scoring failed: {exc}")

    # --- Persist scores (single DB commit) ----------------------------------
    scores: list[int] = []
    with get_db_context() as db:
        for jid, (score, meta) in score_map.items():
            row = db.query(Job).filter(Job.id == jid).first()
            if row:
                row.match_score  = score
                row.raw_metadata = {**(row.raw_metadata or {}), **meta}
                scores.append(score)

    return len(score_map), scores


# ── Summary helpers ──────────────────────────────────────────────────────────

def _count_run_results(start_time: datetime) -> tuple[int, int, int]:
    """
    Use first_seen_at / last_seen_at timestamps to count what happened this run.
    Returns (total_found, new, already_seen).
    """
    with get_db_context() as db:
        new          = db.query(Job).filter(Job.first_seen_at >= start_time).count()
        already_seen = (
            db.query(Job)
            .filter(Job.last_seen_at >= start_time, Job.first_seen_at < start_time)
            .count()
        )
    return new + already_seen, new, already_seen


# ── Main ─────────────────────────────────────────────────────────────────────

def main() -> None:
    # Keyword from CLI arg, e.g.:  python discover.py "data engineer intern"
    # Falls back to first entry of profile's search_queries, then a safe default.
    keyword = (
        sys.argv[1]
        if len(sys.argv) > 1
        else (PROFILE.get("search_queries") or ["software engineer intern"])[0]
    )

    start_time = datetime.utcnow()

    print("=" * 60)
    print("  InternTrack — Discovery Pipeline")
    print(f"  Keyword: {keyword!r}")
    print("=" * 60)

    # ── 1. Indeed ────────────────────────────────────────────────────────────
    print("\n[1/3] Indeed MCP scraper")
    indeed_ok = True
    try:
        run_indeed(PROFILE)
    except Exception as exc:
        print(f"   ⚠️  Indeed scraper failed: {exc}")
        indeed_ok = False

    # ── 2. LinkedIn ──────────────────────────────────────────────────────────
    print("\n[2/3] LinkedIn discovery")
    linkedin_ok = True
    try:
        run_linkedin(PROFILE, keyword)
    except Exception as exc:
        print(f"   ⚠️  LinkedIn discovery failed: {exc}")
        linkedin_ok = False

    if not indeed_ok and not linkedin_ok:
        print("\n❌  Both scrapers failed — nothing to score.")
        return

    # ── 3. Score ─────────────────────────────────────────────────────────────
    print("\n[3/3] Scoring")
    count_scored, scores = score_jobs(PROFILE)

    # ── Summary ──────────────────────────────────────────────────────────────
    total_found, new, already_seen = _count_run_results(start_time)
    avg_score = round(sum(scores) / len(scores)) if scores else 0

    print(f"\n{'━' * 60}")
    print(f"  Discovery complete")
    print(f"{'━' * 60}")
    print(f"  Jobs found        {total_found:>5}")
    print(f"  New               {new:>5}")
    print(f"  Already seen      {already_seen:>5}")
    print(f"  Scored this run   {count_scored:>5}")
    print(f"  Avg score         {avg_score:>4}/100")
    if scores:
        print(f"  Score range       {min(scores):>4} – {max(scores)}")
    print(f"{'━' * 60}")

    if not indeed_ok:
        print("  ⚠️  Indeed scraper did not complete — check MCP connection")
    if not linkedin_ok:
        print("  ⚠️  LinkedIn scraper did not complete — check credentials")


if __name__ == "__main__":
    main()
