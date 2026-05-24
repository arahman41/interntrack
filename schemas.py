"""
schemas.py — Pydantic v2 models for FastAPI request/response bodies.
"""

from __future__ import annotations
from datetime import datetime
from typing import Optional, List
from pydantic import BaseModel, EmailStr, Field
from database.models import Platform, AppStatus, PipelineStage, DMStatus


# ── Candidate ──────────────────────────────────────────────────────────────

class CandidateCreate(BaseModel):
    first_name:        str
    last_name:         str
    email:             EmailStr
    phone:             Optional[str] = None
    linkedin_url:      Optional[str] = None
    portfolio_url:     Optional[str] = None
    university:        Optional[str] = None
    degree:            Optional[str] = None
    gpa:               Optional[str] = None
    grad_month:        Optional[str] = None
    grad_year:         Optional[str] = None
    skills:            Optional[List[str]] = []
    headline:          Optional[str] = None
    resume_path:       Optional[str] = None
    search_queries:    Optional[List[str]] = []
    keyword_blocklist: Optional[List[str]] = []
    keyword_allowlist: Optional[List[str]] = []
    min_match_score:   Optional[int] = 40

class CandidateUpdate(CandidateCreate):
    first_name: Optional[str] = None
    last_name:  Optional[str] = None
    email:      Optional[EmailStr] = None

class CandidateOut(CandidateCreate):
    id:         int
    created_at: datetime
    updated_at: datetime
    model_config = {"from_attributes": True}


# ── Job ────────────────────────────────────────────────────────────────────

class JobCreate(BaseModel):
    external_id:   Optional[str] = None
    title:         str
    company:       str
    platform:      Platform
    url:           Optional[str] = None
    location:      Optional[str] = None
    description:   Optional[str] = None
    match_score:   Optional[int] = None
    is_easy_apply: Optional[bool] = False
    is_external:   Optional[bool] = False
    status:        Optional[str] = "discovered"
    raw_metadata:  Optional[dict] = None

class JobOut(JobCreate):
    id:            int
    first_seen_at: datetime
    last_seen_at:  datetime
    model_config = {"from_attributes": True}

class JobUpdate(BaseModel):
    status:      Optional[str] = None
    match_score: Optional[int] = None


# ── Cover Letter ───────────────────────────────────────────────────────────

class CoverLetterOut(BaseModel):
    id:             int
    body:           str
    ai_generated:   bool
    model_used:     Optional[str]
    created_at:     datetime
    model_config = {"from_attributes": True}


# ── Pipeline Event ─────────────────────────────────────────────────────────

class PipelineEventCreate(BaseModel):
    stage:      PipelineStage
    notes:      Optional[str] = None
    event_date: Optional[datetime] = None

class PipelineEventOut(PipelineEventCreate):
    id:         int
    created_at: datetime
    model_config = {"from_attributes": True}


# ── Application ────────────────────────────────────────────────────────────

class ApplicationCreate(BaseModel):
    candidate_id: int
    job_id:       int
    status:       AppStatus = AppStatus.applied
    skip_reason:  Optional[str] = None
    submitted_at: Optional[datetime] = None

class ApplicationUpdate(BaseModel):
    status:      Optional[AppStatus] = None
    skip_reason: Optional[str] = None

class ApplicationOut(BaseModel):
    id:           int
    candidate_id: int
    job_id:       int
    status:       AppStatus
    skip_reason:  Optional[str]
    submitted_at: Optional[datetime]
    created_at:   datetime
    updated_at:   datetime
    job:          Optional[JobOut] = None
    cover_letter: Optional[CoverLetterOut] = None
    events:       List[PipelineEventOut] = []
    model_config = {"from_attributes": True}


# ── Automation payload (single call from scraper) ─────────────────────────

class AutomationJobPayload(BaseModel):
    """
    What the Playwright scripts POST to /automation/record after each job.
    Combines job + application + cover letter in one request.
    """
    candidate_id:   int
    title:          str
    company:        str
    platform:       Platform
    url:            Optional[str] = None
    location:       Optional[str] = None
    description:    Optional[str] = None
    match_score:    Optional[int] = None
    is_easy_apply:  Optional[bool] = False
    is_external:    Optional[bool] = False
    status:         AppStatus
    skip_reason:    Optional[str] = None
    cover_letter_body: Optional[str] = None
    ai_generated:   Optional[bool] = False
    external_job_id: Optional[str] = None


# ── Outreach ───────────────────────────────────────────────────────────────

class OutreachRecordPayload(BaseModel):
    """What recruiter_outreach.py POSTs to /outreach/record per recruiter found."""
    candidate_id:    int
    linkedin_url:    str
    full_name:       str
    title:           Optional[str] = None
    company:         Optional[str] = None
    relevance_score: Optional[int] = None
    message_body:    str

class RecruiterOut(BaseModel):
    id:              int
    linkedin_url:    str
    full_name:       str
    title:           Optional[str]
    company:         Optional[str]
    relevance_score: Optional[int]
    model_config = {"from_attributes": True}

class OutreachDMOut(BaseModel):
    id:           int
    candidate_id: int
    recruiter_id: int
    message_body: str
    status:       DMStatus
    sent_at:      Optional[datetime]
    replied_at:   Optional[datetime]
    created_at:   datetime
    updated_at:   datetime
    recruiter:    Optional[RecruiterOut] = None
    model_config = {"from_attributes": True}

class OutreachDMUpdate(BaseModel):
    status:     Optional[DMStatus] = None
    sent_at:    Optional[datetime] = None
    replied_at: Optional[datetime] = None


# ── Recruiter Finder ───────────────────────────────────────────────────────

class RecruiterFindRequest(BaseModel):
    candidate_id: int
    company:      str
    max_results:  int = 10

class RecruiterResult(BaseModel):
    full_name:       str
    title:           str
    company:         str
    linkedin_url:    str
    relevance_score: int = 0

class RecruiterFindResponse(BaseModel):
    results: List[RecruiterResult]
    company: str


# ── Cold DM Generator ───────────────────────────────────────────────────────

class DmGenerateRequest(BaseModel):
    candidate_id:           int
    recruiter_name:         str
    recruiter_title:        str
    recruiter_company:      str
    recruiter_linkedin_url: str
    job_description:        str = Field(..., min_length=20)

class DmGenerateResponse(BaseModel):
    message:  str
    provider: str


# ── Cover Letter Generation ─────────────────────────────────────────────────

class CoverLetterGenerateRequest(BaseModel):
    candidate_id:    int
    job_description: str = Field(..., min_length=50)

class CoverLetterGenerateResponse(BaseModel):
    cover_letter: str
    provider:     str


# ── Stats response ─────────────────────────────────────────────────────────

class StatsOut(BaseModel):
    total:          int
    applied:        int
    skipped:        int
    external:       int
    blocked:        int
    errors:         int
    avg_score:      Optional[float]
    by_platform:    dict
    by_stage:       dict
    recent_7_days:  int


# ── Discovery ───────────────────────────────────────────────────────────────

VALID_SOURCES = {"linkedin", "indeed", "github", "handshake", "wellfound"}

class DiscoverRequest(BaseModel):
    keyword:      str
    sources:      List[str] = list(VALID_SOURCES)
    location:     str = "United States"
    days_posted:  int = 7
    candidate_id: int = 1

class DiscoverResponse(BaseModel):
    total_new:        int
    by_source:        dict
    duration_seconds: float
    error:            Optional[str] = None
