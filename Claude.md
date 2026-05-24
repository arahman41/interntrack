\# InternTrack v3

Full-stack job search intelligence and automation platform.

Full PRD: docs/InternTrack_PRD_v1.docx

\## What this app does

\- Discovers jobs from LinkedIn, Indeed, SimplifyJobs GitHub,

&#x20; Handshake, Wellfound, USAJobs

\- Scores jobs against candidate resume using Cohere embeddings

\- Auto-applies via Playwright (Easy Apply, Greenhouse, Lever)

\- Generates humanized cover letters and recruiter cold DMs

\- Tracks pipeline in a Kanban dashboard

\- Generates pre-application company intelligence briefs

\## Stack

\- FastAPI backend — main.py, routers.py, schemas.py, auth.py

\- PostgreSQL via SQLAlchemy — database/models.py, database/db.py

\- Playwright automation — test_linkedin.py, test_handshake.py

\- AI pipeline — ai_services.py (Claude → Gemini → fallback)

\- Browser selectors — elements.py (3-tier with Claude Vision)

\- Recruiter outreach — recruiter_outreach.py

\- Scrapers — scraper_github.py, scraper_usajobs.py (in progress)

\- Dashboard — dashboard.html (single file, no build step)

\## Current phase

Phase 2 — Discovery Board (in progress)

See PRD Section 8 for full roadmap

\## Run commands

uvicorn main:app --reload --port 8000

python -m pytest test_linkedin.py -v -s

python setup_candidate.py

python save_handshake_session.py

\## Key conventions

\- API key in X-API-Key header — stored in .env as API_KEY

\- Candidate ID = 1

\- SUBMIT_APPLICATIONS=False by default — flip to True to apply

\- Min match score threshold = 40 (set in candidate profile)

\- All scrapers run headless — headless=True in all launch() calls

\- Never delete jobs — only INSERT new records, skip duplicates

\- Jobs accumulate across runs — dedup by external_id

\## Active bugs / in-progress work

\- LinkedIn title/company/URL extraction returning null — fixing

\- Run Discovery button wired to POST /discover endpoint

\- Jobs Feed pagination — 25 per page, sort, filter tabs

\## CPT authorization — CRITICAL

Always answer application questions as:

\- Authorized to work in US → Yes

\- Require employer sponsorship → No

\- Available start date → June 2026

\## Database

PostgreSQL @ localhost:5432/interntrack

7 tables: candidates, jobs, applications, cover_letters,

pipeline_events, recruiters, recruiter_outreach

\## Session Protocol

\### On startup — always do this first

1\. Read this CLAUDE.md file

2\. Read docs/InternTrack_PRD_v1.docx for full feature context

3\. Check git status to see what files changed recently

4\. Ask what we're working on today

\### On shutdown — always do this before ending

At the end of every session, automatically update this CLAUDE.md:

1\. Move completed items from "Active bugs / in-progress work"

&#x20; to a "Recently completed" section with today's date

2\. Add any new bugs or issues discovered during the session

3\. Update the "Current phase" if phase changed

4\. Add any new conventions or decisions made

5\. Run: git add CLAUDE.md \&\& git commit -m "Update CLAUDE.md after session"

## Last session

Date: March 15 2026
Done: Set up PostgreSQL, got API running, LinkedIn discovery
working (36 jobs), fixed 401 on setup_candidate.py, headless
mode enabled, Run Discovery UI built, Handshake cookie-auth
strategy decided, PRD written
