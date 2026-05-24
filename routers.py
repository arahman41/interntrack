"""
routers.py — All FastAPI route handlers.

Endpoints:
  POST   /candidates                    create profile
  GET    /candidates/{id}               get profile
  PATCH  /candidates/{id}               update profile

  GET    /jobs                          list jobs (filterable)
  GET    /jobs/{id}                     get one job
  DELETE /jobs/{id}                     remove job

  GET    /applications                  list all (filterable by status/platform)
  GET    /applications/{id}             get one with cover letter + events
  PATCH  /applications/{id}             update status (e.g. mark interviewed)
  DELETE /applications/{id}             remove

  POST   /applications/{id}/events      add pipeline event (interview, offer, etc.)
  GET    /applications/{id}/events      list events for application

  GET    /stats                         dashboard stats
  POST   /automation/record             single endpoint for scraper to POST results
"""

import concurrent.futures
import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Optional, List
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session, joinedload
from sqlalchemy import func, and_, or_

from database import (
    get_db, Candidate, Job, Application, CoverLetter, PipelineEvent,
    Platform, AppStatus, PipelineStage,
    Recruiter, OutreachDM, DMStatus,
)
from schemas import (
    CandidateCreate, CandidateUpdate, CandidateOut,
    JobCreate, JobOut, JobUpdate,
    ApplicationCreate, ApplicationUpdate, ApplicationOut,
    PipelineEventCreate, PipelineEventOut,
    CoverLetterOut, StatsOut,
    AutomationJobPayload,
    OutreachRecordPayload, OutreachDMOut, OutreachDMUpdate,
    CoverLetterGenerateRequest, CoverLetterGenerateResponse,
    RecruiterFindRequest, RecruiterFindResponse, RecruiterResult,
    DmGenerateRequest, DmGenerateResponse,
    DiscoverRequest, DiscoverResponse,
)
from ai_services import generate_cover_letter, humanize_cover_letter, generate_cold_dm
from recruiter_outreach import find_recruiters_for_endpoint

router = APIRouter()


# ══════════════════════════════════════════════════════════════════════════════
#  Candidates
# ══════════════════════════════════════════════════════════════════════════════

@router.post("/candidates", response_model=CandidateOut, status_code=201, tags=["Candidates"])
def create_candidate(payload: CandidateCreate, db: Session = Depends(get_db)):
    existing = db.query(Candidate).filter(Candidate.email == payload.email).first()
    if existing:
        raise HTTPException(400, f"Candidate with email {payload.email} already exists.")
    c = Candidate(**payload.model_dump())
    db.add(c)
    db.commit()
    db.refresh(c)
    return c


@router.get("/candidates/{candidate_id}", response_model=CandidateOut, tags=["Candidates"])
def get_candidate(candidate_id: int, db: Session = Depends(get_db)):
    c = db.query(Candidate).filter(Candidate.id == candidate_id).first()
    if not c:
        raise HTTPException(404, "Candidate not found.")
    return c


@router.patch("/candidates/{candidate_id}", response_model=CandidateOut, tags=["Candidates"])
def update_candidate(candidate_id: int, payload: CandidateUpdate, db: Session = Depends(get_db)):
    c = db.query(Candidate).filter(Candidate.id == candidate_id).first()
    if not c:
        raise HTTPException(404, "Candidate not found.")
    for field, value in payload.model_dump(exclude_unset=True).items():
        setattr(c, field, value)
    c.updated_at = datetime.utcnow()
    db.commit()
    db.refresh(c)
    return c


# ══════════════════════════════════════════════════════════════════════════════
#  Jobs
# ══════════════════════════════════════════════════════════════════════════════

@router.get("/jobs", response_model=List[JobOut], tags=["Jobs"])
def list_jobs(
    status:       Optional[str] = None,
    platform:     Optional[Platform] = None,
    min_score:    Optional[int] = None,
    company:      Optional[str] = None,
    candidate_id: Optional[int] = None,   # accepted for API compat; jobs are platform-global
    sort_by:      Optional[str] = Query("newest", description="newest | score | company"),
    limit:        int = Query(50, le=200),
    offset:       int = 0,
    db: Session = Depends(get_db),
):
    q = db.query(Job)
    if status:
        # Treat NULL status as "discovered" — covers rows created before the
        # status column existed (SQLAlchemy create_all skips the migration's
        # ADD COLUMN IF NOT EXISTS, leaving pre-existing rows with NULL).
        if status == "discovered":
            q = q.filter(or_(Job.status == "discovered", Job.status.is_(None)))
        else:
            q = q.filter(Job.status == status)
    if platform:
        q = q.filter(Job.platform == platform)
    if min_score is not None:
        q = q.filter(Job.match_score >= min_score)
    if company:
        q = q.filter(Job.company.ilike(f"%{company}%"))
    if sort_by == "score":
        q = q.order_by(Job.match_score.desc().nullslast(), Job.first_seen_at.desc())
    elif sort_by == "company":
        q = q.order_by(Job.company.asc(), Job.first_seen_at.desc())
    else:  # newest (default)
        q = q.order_by(Job.first_seen_at.desc())
    return q.offset(offset).limit(limit).all()


@router.get("/jobs/count", tags=["Jobs"])
def count_jobs(
    status:   Optional[str] = None,
    platform: Optional[Platform] = None,
    db: Session = Depends(get_db),
):
    """Return the total number of jobs matching the given filters."""
    q = db.query(func.count(Job.id))
    if status:
        if status == "discovered":
            q = q.filter(or_(Job.status == "discovered", Job.status.is_(None)))
        else:
            q = q.filter(Job.status == status)
    if platform:
        q = q.filter(Job.platform == platform)
    return {"total": q.scalar() or 0}


@router.get("/jobs/{job_id}", response_model=JobOut, tags=["Jobs"])
def get_job(job_id: int, db: Session = Depends(get_db)):
    j = db.query(Job).filter(Job.id == job_id).first()
    if not j:
        raise HTTPException(404, "Job not found.")
    return j


@router.patch("/jobs/{job_id}", response_model=JobOut, tags=["Jobs"])
def update_job(job_id: int, payload: JobUpdate, db: Session = Depends(get_db)):
    """Update job status or score — used by the dashboard Queue button."""
    j = db.query(Job).filter(Job.id == job_id).first()
    if not j:
        raise HTTPException(404, "Job not found.")
    for field, value in payload.model_dump(exclude_unset=True).items():
        setattr(j, field, value)
    j.last_seen_at = datetime.utcnow()
    db.commit()
    db.refresh(j)
    return j


@router.delete("/jobs/{job_id}", status_code=204, tags=["Jobs"])
def delete_job(job_id: int, db: Session = Depends(get_db)):
    j = db.query(Job).filter(Job.id == job_id).first()
    if not j:
        raise HTTPException(404, "Job not found.")
    db.delete(j)
    db.commit()


# ══════════════════════════════════════════════════════════════════════════════
#  Applications
# ══════════════════════════════════════════════════════════════════════════════

@router.get("/applications/exists", tags=["Applications"])
def application_exists(
    candidate_id: int,
    title:        str,
    company:      str,
    platform:     Platform,
    db: Session = Depends(get_db),
):
    """
    Fast duplicate check — returns {"exists": bool}.
    Used by the scraper before attempting to apply.
    Runs a single indexed DB query instead of fetching all records.
    """
    exists = db.query(Application).join(Job).filter(
        and_(
            Application.candidate_id == candidate_id,
            Job.title    == title,
            Job.company  == company,
            Job.platform == platform,
        )
    ).first() is not None
    return {"exists": exists}


@router.get("/applications", response_model=List[ApplicationOut], tags=["Applications"])
def list_applications(
    candidate_id: Optional[int] = None,
    status:       Optional[AppStatus] = None,
    platform:     Optional[Platform] = None,
    limit:        int = Query(50, le=200),
    offset:       int = 0,
    db: Session = Depends(get_db),
):
    q = (
        db.query(Application)
        .options(
            joinedload(Application.job),
            joinedload(Application.cover_letter),
            joinedload(Application.events),
        )
    )
    if candidate_id:
        q = q.filter(Application.candidate_id == candidate_id)
    if status:
        q = q.filter(Application.status == status)
    if platform:
        q = q.join(Job).filter(Job.platform == platform)
    return q.order_by(Application.created_at.desc()).offset(offset).limit(limit).all()


@router.get("/applications/{app_id}", response_model=ApplicationOut, tags=["Applications"])
def get_application(app_id: int, db: Session = Depends(get_db)):
    a = (
        db.query(Application)
        .options(
            joinedload(Application.job),
            joinedload(Application.cover_letter),
            joinedload(Application.events),
        )
        .filter(Application.id == app_id)
        .first()
    )
    if not a:
        raise HTTPException(404, "Application not found.")
    return a


@router.patch("/applications/{app_id}", response_model=ApplicationOut, tags=["Applications"])
def update_application(app_id: int, payload: ApplicationUpdate, db: Session = Depends(get_db)):
    """Update application status — e.g. mark as phone_screen, rejected, offer."""
    a = db.query(Application).filter(Application.id == app_id).first()
    if not a:
        raise HTTPException(404, "Application not found.")
    for field, value in payload.model_dump(exclude_unset=True).items():
        setattr(a, field, value)
    a.updated_at = datetime.utcnow()
    db.commit()
    db.refresh(a)
    return a


@router.delete("/applications/{app_id}", status_code=204, tags=["Applications"])
def delete_application(app_id: int, db: Session = Depends(get_db)):
    a = db.query(Application).filter(Application.id == app_id).first()
    if not a:
        raise HTTPException(404, "Application not found.")
    db.delete(a)
    db.commit()


# ══════════════════════════════════════════════════════════════════════════════
#  Pipeline Events
# ══════════════════════════════════════════════════════════════════════════════

@router.post("/applications/{app_id}/events", response_model=PipelineEventOut, status_code=201, tags=["Pipeline"])
def add_pipeline_event(app_id: int, payload: PipelineEventCreate, db: Session = Depends(get_db)):
    """Add an interview stage, offer, rejection etc. to an application."""
    a = db.query(Application).filter(Application.id == app_id).first()
    if not a:
        raise HTTPException(404, "Application not found.")
    event = PipelineEvent(
        application_id=app_id,
        stage=payload.stage,
        notes=payload.notes,
        event_date=payload.event_date or datetime.utcnow(),
    )
    db.add(event)
    db.commit()
    db.refresh(event)
    return event


@router.get("/applications/{app_id}/events", response_model=List[PipelineEventOut], tags=["Pipeline"])
def list_pipeline_events(app_id: int, db: Session = Depends(get_db)):
    return (
        db.query(PipelineEvent)
        .filter(PipelineEvent.application_id == app_id)
        .order_by(PipelineEvent.event_date.asc())
        .all()
    )


# ══════════════════════════════════════════════════════════════════════════════
#  Stats  (powers the dashboard)
# ══════════════════════════════════════════════════════════════════════════════

@router.get("/stats", response_model=StatsOut, tags=["Stats"])
def get_stats(candidate_id: Optional[int] = None, db: Session = Depends(get_db)):
    q = db.query(Application)
    if candidate_id:
        q = q.filter(Application.candidate_id == candidate_id)

    all_apps = q.all()
    total    = len(all_apps)

    def count_status(s):
        return sum(1 for a in all_apps if a.status == s)

    # Average score from jobs
    job_ids  = [a.job_id for a in all_apps]
    jobs     = db.query(Job).filter(Job.id.in_(job_ids)).all() if job_ids else []
    scores   = [j.match_score for j in jobs if j.match_score is not None]
    avg      = round(sum(scores) / len(scores), 1) if scores else None

    # By platform
    platform_counts = {}
    for a in all_apps:
        j = next((jb for jb in jobs if jb.id == a.job_id), None)
        if j:
            p = j.platform.value
            platform_counts[p] = platform_counts.get(p, 0) + 1

    # By pipeline stage
    all_events = db.query(PipelineEvent).filter(
        PipelineEvent.application_id.in_([a.id for a in all_apps])
    ).all() if all_apps else []
    stage_counts = {}
    for e in all_events:
        s = e.stage.value
        stage_counts[s] = stage_counts.get(s, 0) + 1

    # Recent 7 days
    week_ago = datetime.utcnow() - timedelta(days=7)
    recent   = sum(1 for a in all_apps if a.created_at and a.created_at >= week_ago)

    return StatsOut(
        total=total,
        applied=count_status(AppStatus.applied),
        skipped=count_status(AppStatus.skipped),
        external=count_status(AppStatus.external),
        blocked=count_status(AppStatus.blocked),
        errors=count_status(AppStatus.error),
        avg_score=avg,
        by_platform=platform_counts,
        by_stage=stage_counts,
        recent_7_days=recent,
    )


# ══════════════════════════════════════════════════════════════════════════════
#  Automation endpoint  (Playwright scripts POST here)
# ══════════════════════════════════════════════════════════════════════════════

@router.post("/automation/record", response_model=ApplicationOut, status_code=201, tags=["Automation"])
def record_automation_result(payload: AutomationJobPayload, db: Session = Depends(get_db)):
    """
    Single endpoint the automation scripts call after processing each job.
    Upserts the job, creates the application, stores the cover letter.
    """
    # ── Upsert Job ────────────────────────────────────────────────────────
    job = None
    if payload.external_job_id:
        job = db.query(Job).filter(Job.external_id == payload.external_job_id).first()

    if not job:
        # Check by title + company + platform to avoid dupes
        job = db.query(Job).filter(
            and_(
                Job.title    == payload.title,
                Job.company  == payload.company,
                Job.platform == payload.platform,
            )
        ).first()

    if job:
        pass  # existing job — never overwrite any fields
    else:
        job = Job(
            external_id   = payload.external_job_id,
            title         = payload.title,
            company       = payload.company,
            platform      = payload.platform,
            url           = payload.url,
            location      = payload.location,
            description   = payload.description,
            match_score   = payload.match_score,
            is_easy_apply = payload.is_easy_apply,
            is_external   = payload.is_external,
        )
        db.add(job)
        db.flush()  # get job.id

    # ── Check for existing application ────────────────────────────────────
    existing_app = db.query(Application).filter(
        and_(
            Application.candidate_id == payload.candidate_id,
            Application.job_id       == job.id,
        )
    ).first()
    if existing_app:
        db.commit()
        return existing_app

    # ── Create Application ────────────────────────────────────────────────
    app = Application(
        candidate_id = payload.candidate_id,
        job_id       = job.id,
        status       = payload.status,
        skip_reason  = payload.skip_reason,
        submitted_at = datetime.utcnow() if payload.status == AppStatus.applied else None,
    )
    db.add(app)
    db.flush()

    # ── Store Cover Letter ────────────────────────────────────────────────
    if payload.cover_letter_body:
        cl = CoverLetter(
            application_id  = app.id,
            body            = payload.cover_letter_body,
            ai_generated    = payload.ai_generated or False,
            model_used      = "claude-haiku-4-5-20251001" if payload.ai_generated else None,
        )
        db.add(cl)

    # ── Auto-add applied pipeline event ───────────────────────────────────
    if payload.status == AppStatus.applied:
        event = PipelineEvent(
            application_id = app.id,
            stage          = PipelineStage.applied,
        )
        db.add(event)

    db.commit()
    db.refresh(app)
    return app


# ══════════════════════════════════════════════════════════════════════════════
#  Outreach  (Recruiter discovery + DM queue)
# ══════════════════════════════════════════════════════════════════════════════

@router.post("/outreach/record", response_model=OutreachDMOut, status_code=201, tags=["Outreach"])
def record_outreach(payload: OutreachRecordPayload, db: Session = Depends(get_db)):
    """
    Called by recruiter_outreach.py for each recruiter found.
    Upserts the recruiter by linkedin_url, then creates a DM record if one
    doesn't already exist for this candidate+recruiter pair.
    """
    # ── Upsert Recruiter ──────────────────────────────────────────────────
    recruiter = db.query(Recruiter).filter(
        Recruiter.linkedin_url == payload.linkedin_url
    ).first()

    if recruiter:
        # Refresh any updated fields
        if payload.title:
            recruiter.title = payload.title
        if payload.relevance_score is not None:
            recruiter.relevance_score = payload.relevance_score
    else:
        recruiter = Recruiter(
            linkedin_url    = payload.linkedin_url,
            full_name       = payload.full_name,
            title           = payload.title,
            company         = payload.company,
            relevance_score = payload.relevance_score,
        )
        db.add(recruiter)
        db.flush()

    # ── Deduplicate DMs ───────────────────────────────────────────────────
    existing = db.query(OutreachDM).filter(
        and_(
            OutreachDM.candidate_id == payload.candidate_id,
            OutreachDM.recruiter_id == recruiter.id,
        )
    ).first()
    if existing:
        db.commit()
        return existing

    # ── Create DM ─────────────────────────────────────────────────────────
    dm = OutreachDM(
        candidate_id = payload.candidate_id,
        recruiter_id = recruiter.id,
        message_body = payload.message_body,
        status       = DMStatus.pending,
    )
    db.add(dm)
    db.commit()
    db.refresh(dm)
    return dm


@router.get("/outreach", response_model=List[OutreachDMOut], tags=["Outreach"])
def list_outreach(
    candidate_id: Optional[int] = None,
    status:       Optional[DMStatus] = None,
    limit:        int = Query(50, le=200),
    offset:       int = 0,
    db: Session = Depends(get_db),
):
    """List recruiter DMs — powers the Outreach page in the dashboard."""
    q = db.query(OutreachDM).options(joinedload(OutreachDM.recruiter))
    if candidate_id:
        q = q.filter(OutreachDM.candidate_id == candidate_id)
    if status:
        q = q.filter(OutreachDM.status == status)
    return q.order_by(OutreachDM.created_at.desc()).offset(offset).limit(limit).all()


@router.patch("/outreach/{dm_id}", response_model=OutreachDMOut, tags=["Outreach"])
def update_outreach(dm_id: int, payload: OutreachDMUpdate, db: Session = Depends(get_db)):
    """Update DM status (sent / replied / no_reply / skipped) from the dashboard."""
    dm = db.query(OutreachDM).filter(OutreachDM.id == dm_id).first()
    if not dm:
        raise HTTPException(404, "DM not found.")
    for field, value in payload.model_dump(exclude_unset=True).items():
        setattr(dm, field, value)
    dm.updated_at = datetime.utcnow()
    db.commit()
    db.refresh(dm)
    return dm


# ══════════════════════════════════════════════════════════════════════════════
#  Cover Letter Generation  (dashboard CL generator tab)
# ══════════════════════════════════════════════════════════════════════════════

@router.post("/cover-letter/generate", response_model=CoverLetterGenerateResponse, tags=["Cover Letter"])
def generate_cover_letter_endpoint(
    payload: CoverLetterGenerateRequest,
    db: Session = Depends(get_db),
):
    """
    Generate and humanize a cover letter from a pasted job description.
    Uses the candidate's stored profile, runs the existing AI pipeline,
    then applies a style humanizer pass before returning.
    """
    candidate = db.query(Candidate).filter(Candidate.id == payload.candidate_id).first()
    if not candidate:
        raise HTTPException(404, "Candidate not found.")

    profile = {
        "first_name":        candidate.first_name,
        "last_name":         candidate.last_name,
        "email":             candidate.email,
        "phone":             candidate.phone or "",
        "university":        candidate.university or "",
        "degree":            candidate.degree or "",
        "gpa":               candidate.gpa or "",
        "grad_month":        candidate.grad_month or "",
        "grad_year":         candidate.grad_year or "",
        "skills":            candidate.skills or [],
        "headline":          candidate.headline or "",
        "anthropic_api_key": os.environ.get("ANTHROPIC_API_KEY", ""),
        "gemini_api_key":    os.environ.get("GEMINI_API_KEY", ""),
        "tavily_api_key":    os.environ.get("TAVILY_API_KEY", ""),
    }

    # Pass 1: generate initial draft (title/company inferred by AI from JD)
    draft, provider = generate_cover_letter(
        title="",
        company="",
        jd=payload.job_description,
        profile=profile,
    )

    # Pass 2: humanize — enforce style rules and 4-paragraph structure
    humanized = humanize_cover_letter(draft, payload.job_description, profile)

    return CoverLetterGenerateResponse(cover_letter=humanized, provider=provider)


# ══════════════════════════════════════════════════════════════════════════════
#  Recruiter Finder  (launches Playwright, searches LinkedIn people search)
# ══════════════════════════════════════════════════════════════════════════════

@router.post("/recruiters/find", response_model=RecruiterFindResponse, tags=["Recruiters"])
def find_recruiters(payload: RecruiterFindRequest, db: Session = Depends(get_db)):
    """
    Search LinkedIn for recruiters at a given company and return their
    name, title, LinkedIn URL, and relevance score.
    Runs headless Playwright in the current thread (FastAPI runs sync endpoints
    in a thread pool automatically — no event-loop blocking).
    Requires LINKEDIN_EMAIL and LINKEDIN_PASSWORD in .env.
    """
    _ = db.query(Candidate).filter(Candidate.id == payload.candidate_id).first()
    if not _:
        raise HTTPException(404, "Candidate not found.")

    profile = {
        "linkedin_email":    os.environ.get("LINKEDIN_EMAIL", ""),
        "linkedin_password": os.environ.get("LINKEDIN_PASSWORD", ""),
    }
    if not profile["linkedin_email"] or not profile["linkedin_password"]:
        raise HTTPException(
            422,
            "LINKEDIN_EMAIL and LINKEDIN_PASSWORD must be set in .env to use recruiter search.",
        )

    try:
        results = find_recruiters_for_endpoint(
            payload.company, profile, payload.max_results
        )
    except RuntimeError as e:
        raise HTTPException(422, str(e))
    except Exception as e:
        raise HTTPException(500, f"Search failed: {e}")

    return RecruiterFindResponse(
        results=[RecruiterResult(**r) for r in results],
        company=payload.company,
    )


# ══════════════════════════════════════════════════════════════════════════════
#  Cold DM Generation  (dashboard outreach tab)
# ══════════════════════════════════════════════════════════════════════════════

@router.post("/outreach/generate", response_model=DmGenerateResponse, tags=["Outreach"])
def generate_dm_endpoint(payload: DmGenerateRequest, db: Session = Depends(get_db)):
    """
    Generate a cold LinkedIn DM tailored to a specific recruiter and job opening.
    Uses the candidate's stored profile for the win/metric line and sign-off.
    """
    candidate = db.query(Candidate).filter(Candidate.id == payload.candidate_id).first()
    if not candidate:
        raise HTTPException(404, "Candidate not found.")

    profile = {
        "first_name":        candidate.first_name,
        "last_name":         candidate.last_name,
        "email":             candidate.email,
        "linkedin_url":      candidate.linkedin_url or "",
        "university":        candidate.university or "",
        "degree":            candidate.degree or "",
        "gpa":               candidate.gpa or "",
        "skills":            candidate.skills or [],
        "headline":          candidate.headline or "",
        "anthropic_api_key": os.environ.get("ANTHROPIC_API_KEY", ""),
        "gemini_api_key":    os.environ.get("GEMINI_API_KEY", ""),
    }

    message, provider = generate_cold_dm(
        recruiter_name         = payload.recruiter_name,
        recruiter_title        = payload.recruiter_title,
        recruiter_company      = payload.recruiter_company,
        recruiter_linkedin_url = payload.recruiter_linkedin_url,
        jd                     = payload.job_description,
        profile                = profile,
    )

    return DmGenerateResponse(message=message, provider=provider)


# ══════════════════════════════════════════════════════════════════════════════
#  Discovery  (unified multi-source job scraping)
# ══════════════════════════════════════════════════════════════════════════════

_VALID_SOURCES   = {"linkedin", "indeed", "github", "handshake", "wellfound", "builtin", "usajobs", "remoteok", "glassdoor", "dice", "weworkremotely", "aijobs"}
_SCRAPER_TIMEOUT = 60   # seconds per scraper before we give up and move on

# ── In-process status flag (single-process dev server only) ──────────────────
_discover_lock  = threading.Lock()
_discover_state: dict = {"running": False, "started_at": None, "keyword": None}


def _set_discover_state(running: bool, keyword: str | None = None) -> None:
    with _discover_lock:
        _discover_state["running"]    = running
        _discover_state["started_at"] = datetime.utcnow() if running else None
        _discover_state["keyword"]    = keyword if running else None


def _run_scraper(source: str, keyword: str, location: str) -> int:
    """Import and call a single scraper's discover_for_endpoint in a thread."""
    if source == "github":
        from scraper_github import discover_for_endpoint
    elif source == "indeed":
        from scraper_indeed import discover_for_endpoint
    elif source == "wellfound":
        from scraper_wellfound import discover_for_endpoint
    elif source == "linkedin":
        from test_linkedin import discover_for_endpoint
    elif source == "handshake":
        from test_handshake import discover_for_endpoint
    elif source == "builtin":
        from scraper_builtin import discover_for_endpoint
    elif source == "usajobs":
        from scraper_usajobs import discover_for_endpoint
    elif source == "remoteok":
        from scraper_remoteok import discover_for_endpoint
    elif source == "glassdoor":
        from scraper_glassdoor import discover_for_endpoint
    elif source == "dice":
        from scraper_dice import discover_for_endpoint
    elif source == "weworkremotely":
        from scraper_weworkremotely import discover_for_endpoint
    elif source == "aijobs":
        from scraper_aijobs import discover_for_endpoint
    else:
        return 0
    return discover_for_endpoint(keyword, location)


@router.get("/discover/status", tags=["Discovery"])
def get_discover_status():
    """Return whether a discovery run is currently in progress."""
    with _discover_lock:
        state = dict(_discover_state)
    return {
        "running":    state["running"],
        "started_at": state["started_at"].isoformat() if state["started_at"] else None,
        "keyword":    state["keyword"],
    }


@router.post("/discover", response_model=DiscoverResponse, tags=["Discovery"])
def run_discovery(payload: DiscoverRequest):
    """
    Run job discovery across the requested sources and return a summary.
    Each scraper runs in a thread with a 60-second timeout — a hanging
    browser or slow API will never block the whole request forever.
    Always returns a response even if every scraper fails.
    """
    sources     = [s.lower() for s in payload.sources if s.lower() in _VALID_SOURCES]
    by_source:  dict = {}
    first_error: str | None = None
    t0 = time.time()

    _set_discover_state(True, payload.keyword)
    try:
        for source in sources:
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(_run_scraper, source, payload.keyword, payload.location)
                try:
                    n = future.result(timeout=_SCRAPER_TIMEOUT)
                    by_source[source] = n
                except concurrent.futures.TimeoutError:
                    msg = f"{source}: timed out after {_SCRAPER_TIMEOUT}s"
                    print(f"  [discover] {msg}")
                    by_source[source] = 0
                    first_error = first_error or msg
                except Exception as exc:
                    msg = f"{source}: {exc}"
                    print(f"  [discover] {msg}")
                    by_source[source] = 0
                    first_error = first_error or msg
    finally:
        _set_discover_state(False)

    return DiscoverResponse(
        total_new        = sum(by_source.values()),
        by_source        = by_source,
        duration_seconds = round(time.time() - t0, 2),
        error            = first_error,
    )


@router.get("/discover/stream", tags=["Discovery"])
def stream_discovery(
    keyword:      str = Query("software engineer intern"),
    sources:      str = Query("linkedin,indeed,github,handshake,wellfound"),
    location:     str = Query("United States"),
    days_posted:  int = Query(7),
    candidate_id: int = Query(1),
):
    """
    SSE endpoint — streams discovery progress one source at a time.
    Each scraper runs in a thread with a 60-second timeout so the stream
    always terminates with a "complete" event.

    Events emitted:
      data: {"source": "github",  "status": "running"}
      data: {"source": "github",  "status": "done",  "count": 47}
      data: {"source": "github",  "status": "error", "error": "..."}
      data: {"status": "complete", "total": 59}
    """
    source_list = [
        s.strip().lower()
        for s in sources.split(",")
        if s.strip().lower() in _VALID_SOURCES   # includes "builtin"
    ]

    def _ev(payload: dict) -> str:
        return f"data: {json.dumps(payload)}\n\n"

    def generate():
        _set_discover_state(True, keyword)
        total = 0
        try:
            for source in source_list:
                yield _ev({"source": source, "status": "running"})
                with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                    future = pool.submit(_run_scraper, source, keyword, location)
                    try:
                        n = future.result(timeout=_SCRAPER_TIMEOUT)
                        total += n
                        yield _ev({"source": source, "status": "done", "count": n})
                    except concurrent.futures.TimeoutError:
                        err = f"timed out after {_SCRAPER_TIMEOUT}s"
                        print(f"  [stream] {source} {err}")
                        yield _ev({"source": source, "status": "error", "error": err})
                    except Exception as exc:
                        print(f"  [stream] {source} failed: {exc}")
                        yield _ev({"source": source, "status": "error", "error": str(exc)})
        finally:
            _set_discover_state(False)
            yield _ev({"status": "complete", "total": total})

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={
            "Cache-Control":     "no-cache",
            "Connection":        "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
