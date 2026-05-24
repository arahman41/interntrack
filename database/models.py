"""
models.py — SQLAlchemy ORM models for InternTrack.

Tables:
  candidates      — your profile (one row)
  jobs            — every job seen, regardless of outcome
  applications    — one row per apply attempt (linked to job)
  cover_letters   — AI-generated letters stored per application
  pipeline_events — interview stages, responses, outcomes
"""

from datetime import datetime
from sqlalchemy import (
    Column, Integer, String, Float, Text, Boolean,
    DateTime, ForeignKey, Enum as SAEnum, JSON
)
from sqlalchemy.orm import relationship, declarative_base
import enum

Base = declarative_base()


# ── Enums ──────────────────────────────────────────────────────────────────

class Platform(str, enum.Enum):
    linkedin  = "linkedin"
    handshake = "handshake"
    indeed    = "indeed"
    simplify  = "simplify"
    wellfound = "wellfound"
    builtin   = "builtin"
    usajobs   = "usajobs"
    remoteok  = "remoteok"
    glassdoor = "glassdoor"
    dice           = "dice"
    weworkremotely = "weworkremotely"
    aijobs         = "aijobs"


class AppStatus(str, enum.Enum):
    applied    = "applied"
    skipped    = "skipped"
    external   = "external"
    blocked    = "blocked"
    error      = "error"
    low_score  = "low_score"


class PipelineStage(str, enum.Enum):
    applied       = "applied"
    phone_screen  = "phone_screen"
    interview     = "interview"
    final_round   = "final_round"
    offer         = "offer"
    rejected      = "rejected"
    withdrawn     = "withdrawn"


class DMStatus(str, enum.Enum):
    pending  = "pending"
    sent     = "sent"
    replied  = "replied"
    no_reply = "no_reply"
    skipped  = "skipped"


# ── Tables ─────────────────────────────────────────────────────────────────

class Candidate(Base):
    __tablename__ = "candidates"

    id              = Column(Integer, primary_key=True, index=True)
    first_name      = Column(String(100), nullable=False)
    last_name       = Column(String(100), nullable=False)
    email           = Column(String(255), unique=True, nullable=False)
    phone           = Column(String(30))
    linkedin_url    = Column(String(500))
    portfolio_url   = Column(String(500))
    university      = Column(String(255))
    degree          = Column(String(255))
    gpa             = Column(String(10))
    grad_month      = Column(String(20))
    grad_year       = Column(String(10))
    skills          = Column(JSON)          # list of strings
    headline        = Column(Text)
    resume_path     = Column(String(1000))
    search_queries  = Column(JSON)          # list of search strings
    keyword_blocklist = Column(JSON)
    keyword_allowlist = Column(JSON)
    min_match_score = Column(Integer, default=40)
    created_at      = Column(DateTime, default=datetime.utcnow)
    updated_at      = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    applications = relationship("Application", back_populates="candidate")


class Job(Base):
    __tablename__ = "jobs"

    id              = Column(Integer, primary_key=True, index=True)
    external_id     = Column(String(500), unique=True, index=True)  # platform job ID
    title           = Column(String(500), nullable=False)
    company         = Column(String(500), nullable=False)
    platform        = Column(SAEnum(Platform), nullable=False)
    url             = Column(String(2000))
    location        = Column(String(255))
    description     = Column(Text)
    match_score     = Column(Integer)       # 0-100
    is_easy_apply   = Column(Boolean, default=False)
    is_external     = Column(Boolean, default=False)
    status          = Column(String(50), default="discovered")
    raw_metadata    = Column(JSON)          # any extra fields from scraping
    salary_estimate = Column(String(500))
    first_seen_at   = Column(DateTime, default=datetime.utcnow)
    last_seen_at    = Column(DateTime, default=datetime.utcnow)

    applications = relationship("Application", back_populates="job")


class Application(Base):
    __tablename__ = "applications"

    id              = Column(Integer, primary_key=True, index=True)
    candidate_id    = Column(Integer, ForeignKey("candidates.id"), nullable=False)
    job_id          = Column(Integer, ForeignKey("jobs.id"), nullable=False)
    status          = Column(SAEnum(AppStatus), nullable=False, default=AppStatus.applied)
    skip_reason     = Column(String(500))   # why it was skipped/blocked
    submitted_at    = Column(DateTime)
    created_at      = Column(DateTime, default=datetime.utcnow)
    updated_at      = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    candidate    = relationship("Candidate", back_populates="applications")
    job          = relationship("Job", back_populates="applications")
    cover_letter = relationship("CoverLetter", back_populates="application", uselist=False)
    events       = relationship("PipelineEvent", back_populates="application")


class CoverLetter(Base):
    __tablename__ = "cover_letters"

    id              = Column(Integer, primary_key=True, index=True)
    application_id  = Column(Integer, ForeignKey("applications.id"), unique=True, nullable=False)
    body            = Column(Text, nullable=False)
    ai_generated    = Column(Boolean, default=False)
    model_used      = Column(String(100))
    prompt_snapshot = Column(Text)          # the prompt that generated it
    created_at      = Column(DateTime, default=datetime.utcnow)

    application = relationship("Application", back_populates="cover_letter")


class PipelineEvent(Base):
    __tablename__ = "pipeline_events"

    id              = Column(Integer, primary_key=True, index=True)
    application_id  = Column(Integer, ForeignKey("applications.id"), nullable=False)
    stage           = Column(SAEnum(PipelineStage), nullable=False)
    notes           = Column(Text)
    event_date      = Column(DateTime, default=datetime.utcnow)
    created_at      = Column(DateTime, default=datetime.utcnow)

    application = relationship("Application", back_populates="events")


# ── Outreach ────────────────────────────────────────────────────────────────

class Recruiter(Base):
    __tablename__ = "recruiters"

    id              = Column(Integer, primary_key=True, index=True)
    linkedin_url    = Column(String(500), unique=True, index=True, nullable=False)
    full_name       = Column(String(255), nullable=False)
    title           = Column(String(255))
    company         = Column(String(255))
    relevance_score = Column(Integer)           # 0-100
    first_seen_at   = Column(DateTime, default=datetime.utcnow)

    outreach_dms = relationship("OutreachDM", back_populates="recruiter")


class OutreachDM(Base):
    __tablename__ = "outreach_dms"

    id           = Column(Integer, primary_key=True, index=True)
    candidate_id = Column(Integer, ForeignKey("candidates.id"), nullable=False)
    recruiter_id = Column(Integer, ForeignKey("recruiters.id"), nullable=False)
    message_body = Column(Text, nullable=False)
    status       = Column(SAEnum(DMStatus), nullable=False, default=DMStatus.pending)
    sent_at      = Column(DateTime)
    replied_at   = Column(DateTime)
    created_at   = Column(DateTime, default=datetime.utcnow)
    updated_at   = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    recruiter = relationship("Recruiter", back_populates="outreach_dms")
    candidate = relationship("Candidate")
