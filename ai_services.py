"""
ai_services.py — Unified AI provider layer for InternTrack.

Providers integrated:
  ┌─────────────────────────────────────────────────────────────────┐
  │  Cover Letters  →  Claude Haiku → Gemini Flash → Template       │
  │  Match Scoring  →  Cohere Embeddings (semantic similarity)      │
  │                    falls back to Gemini/Claude LLM scoring      │
  │  Skill Extract  →  HuggingFace NER (bert-base-NER)              │
  │                    used to enrich keyword filter & scoring       │
  │  Company Intel  →  Tavily Search → injected into cover letters  │
  └─────────────────────────────────────────────────────────────────┘

All keys are optional — the system degrades gracefully:
  No keys at all  →  template cover letter, keyword-based scoring
  Gemini only     →  AI cover letters + LLM scoring (free)
  + Cohere        →  semantic match scoring (much more accurate)
  + Tavily        →  company-aware cover letters (higher response rate)
  + HuggingFace   →  automatic skill extraction from JDs
  + Anthropic     →  best quality cover letters, Vision fallback
"""

from __future__ import annotations

import os
import json
import hashlib
import time
from functools import lru_cache
from typing import Optional
import requests

try:
    from tavily import TavilyClient as _TavilyClient
    _HAS_TAVILY_SDK = True
except ImportError:
    _HAS_TAVILY_SDK = False

# ══════════════════════════════════════════════════════════════════════════════
#  In-memory caches  (avoid redundant API calls within a session)
# ══════════════════════════════════════════════════════════════════════════════

_embedding_cache:        dict[str, list[float]] = {}   # text hash → embedding vector
_company_cache:          dict[str, str]         = {}   # company name → research summary
_ner_cache:              dict[str, list[str]]   = {}   # text hash → extracted skills
_tavily_client_instance: Optional[object]       = None  # reused across calls


def _hash(text: str) -> str:
    return hashlib.md5(text.encode()).hexdigest()[:16]


def _get_tavily_client() -> Optional[object]:
    """Return a cached TavilyClient, or None if the SDK or key is missing."""
    global _tavily_client_instance
    if _tavily_client_instance is not None:
        return _tavily_client_instance
    if not _HAS_TAVILY_SDK:
        return None
    key = os.environ.get("TAVILY_API_KEY", "")
    if not key:
        return None
    _tavily_client_instance = _TavilyClient(api_key=key)
    return _tavily_client_instance


def search_tavily(query: str, max_results: int = 5) -> list[dict]:
    """
    Run a Tavily advanced search and return the results list.
    Returns [] if the SDK is unavailable or the key is not set.
    """
    client = _get_tavily_client()
    if client is None:
        return []
    try:
        response = client.search(
            query=query,
            max_results=max_results,
            search_depth="advanced",
        )
        return response.get("results", [])
    except Exception as e:
        print(f"   Tavily search error ({query[:50]!r}): {e}")
        return []


def format_tavily_results(results: list[dict], max_chars: int = 800) -> str:
    """Flatten Tavily result dicts into a single text block for LLM synthesis."""
    parts = []
    for r in results:
        content = r.get("content") or r.get("raw_content") or ""
        if content:
            parts.append(content[:200])
    return " ".join(parts)[:max_chars]


# ══════════════════════════════════════════════════════════════════════════════
#  1.  COVER LETTERS
#      Priority: Claude Haiku → Gemini 2.0 Flash → Template
# ══════════════════════════════════════════════════════════════════════════════

def generate_cover_letter(
    title: str,
    company: str,
    jd: str,
    profile: dict,
    company_intel: str = "",
) -> tuple[str, str]:
    """
    Generate a cover letter for a job application.

    Returns (cover_letter_body, provider_used)
    provider_used is one of: "claude", "gemini", "template"

    company_intel is an optional string of recent company info from Tavily,
    injected into the prompt to make the letter more specific.
    """
    prompt = _build_cl_prompt(title, company, jd, profile, company_intel)

    # Try Claude first
    anthropic_key = profile.get("anthropic_api_key") or os.environ.get("ANTHROPIC_API_KEY", "")
    if anthropic_key:
        result = _call_claude(prompt, anthropic_key, max_tokens=450)
        if result:
            return _wrap_letter(result, company, profile), "claude"

    # Fall back to Gemini
    gemini_key = profile.get("gemini_api_key") or os.environ.get("GEMINI_API_KEY", "")
    if gemini_key:
        result = _call_gemini(prompt, gemini_key, max_tokens=450)
        if result:
            return _wrap_letter(result, company, profile), "gemini"

    # Final fallback — template
    return _template_cover_letter(title, company, profile), "template"


def _build_cl_prompt(
    title: str, company: str, jd: str, profile: dict, company_intel: str
) -> str:
    intel_section = (
        f"\nRECENT COMPANY INFO (use 1 specific detail from this):\n{company_intel[:400]}"
        if company_intel else ""
    )
    return f"""Write a concise, professional cover letter for this internship application.

CANDIDATE:
Name: {profile['first_name']} {profile['last_name']}
University: {profile['university']} — {profile['degree']}
Graduating: {profile['grad_month']} {profile['grad_year']} | GPA: {profile['gpa']}
Skills: {', '.join(profile.get('skills', []))}
Background: {profile.get('headline', '')}

JOB: {title} at {company}
JOB DESCRIPTION:
{jd[:1200]}
{intel_section}

RULES:
- Exactly 3 paragraphs, under 250 words total
- Paragraph 1: Specific enthusiasm — reference ONE concrete thing from the JD or company info
- Paragraph 2: Match exactly 2-3 of the candidate's skills to requirements in the JD
- Paragraph 3: Confident, brief call to action
- Tone: direct and confident, not sycophantic
- Do NOT start with "I am writing to express my interest"
- Output ONLY the letter body — no subject line, no date, no address headers"""


def _wrap_letter(body: str, company: str, profile: dict) -> str:
    return (
        f"Dear Hiring Team at {company},\n\n"
        f"{body}\n\n"
        f"Sincerely,\n"
        f"{profile['first_name']} {profile['last_name']}\n"
        f"{profile.get('email', '')} | {profile.get('phone', '')}"
    )


def _template_cover_letter(title: str, company: str, profile: dict) -> str:
    skills = ", ".join(profile.get("skills", [])[:4])
    return (
        f"Dear Hiring Team at {company},\n\n"
        f"I am excited to apply for the {title} position. As a "
        f"{profile.get('degree', 'Computer Science')} student at "
        f"{profile.get('university', 'my university')} graduating "
        f"{profile.get('grad_month', '')} {profile.get('grad_year', '')}, "
        f"I bring hands-on experience in {skills}.\n\n"
        f"{profile.get('headline', '')} I would welcome the chance to contribute "
        f"to {company} this summer.\n\n"
        f"Thank you for your consideration.\n\n"
        f"Sincerely,\n"
        f"{profile['first_name']} {profile['last_name']}\n"
        f"{profile.get('email', '')} | {profile.get('phone', '')}"
    )


# ══════════════════════════════════════════════════════════════════════════════
#  1b. HUMANIZER — second-pass style rewrite for the dashboard CL generator
# ══════════════════════════════════════════════════════════════════════════════

def humanize_cover_letter(draft: str, jd: str, profile: dict) -> str:
    """
    Run a second AI pass on a generated cover letter to enforce strict style rules:
    strip filler phrases, enforce 4-paragraph structure, add specific JD references.
    Returns the humanized letter, or the original draft if no AI key is available.
    """
    prompt = _build_humanize_prompt(draft, jd, profile)

    anthropic_key = profile.get("anthropic_api_key") or os.environ.get("ANTHROPIC_API_KEY", "")
    if anthropic_key:
        result = _call_claude(prompt, anthropic_key, max_tokens=700)
        if result:
            return result

    gemini_key = profile.get("gemini_api_key") or os.environ.get("GEMINI_API_KEY", "")
    if gemini_key:
        result = _call_gemini(prompt, gemini_key, max_tokens=700)
        if result:
            return result

    return draft  # no AI available — return the original draft unchanged


def _build_humanize_prompt(draft: str, jd: str, profile: dict) -> str:
    sign_off = (
        f"Best,\n{profile['first_name']} {profile['last_name']}\n"
        f"{profile.get('email', '')} | {profile.get('phone', '')}"
    )
    candidate_summary = (
        f"{profile['first_name']} {profile['last_name']}, "
        f"{profile.get('degree', '')} at {profile.get('university', '')}, "
        f"graduating {profile.get('grad_month', '')} {profile.get('grad_year', '')}. "
        f"Skills: {', '.join(profile.get('skills', []))}. "
        f"Background: {profile.get('headline', '')}"
    )
    return f"""Rewrite this cover letter draft applying ALL rules below. Output the complete ready-to-send letter.

REMOVE IMMEDIATELY:
- Em dashes (—) — replace with a comma or restructure the sentence
- The phrase "I am writing to express"
- Superficial -ing padding words: "showcasing", "demonstrating", "leveraging",
  "utilizing", "highlighting", "displaying"
- Rule-of-three lists (e.g. "X, Y, and Z" used for padding instead of substance)
- "passionate about", "I would be a great fit", "I am excited to", "I look forward to"
- Sycophantic openers or closers of any kind

STYLE RULES:
- First person, direct, confident — never sycophantic
- Vary sentence length deliberately: mix short punchy sentences with longer ones
- Every claim must be tied to something SPECIFIC stated in the job description
- No filler transitions ("Additionally,", "Furthermore,", "Moreover,")

EXACT STRUCTURE — exactly 4 paragraphs:
Para 1 (2–3 sentences): How I found the role + one specific thing about this
  company that genuinely caught my attention (pull a real detail from the JD).
Para 2 (3–4 sentences): My relevant experience tied directly to their top 3
  stated requirements — use their EXACT phrasing from the JD, not paraphrases.
Para 3 (2–3 sentences): One concrete achievement with a specific number,
  percentage, or measurable result. If none is in the draft, construct a
  plausible one grounded in the candidate's skills and background.
Para 4 (2 sentences max): What I am looking for and why this role specifically
  fits. Direct, no pleasantries.

SALUTATION: Start with "Dear [Company] Team," — extract the company name from the JD.
SIGN-OFF: End with exactly this block:
{sign_off}

CANDIDATE BACKGROUND:
{candidate_summary}

JOB DESCRIPTION:
{jd[:1500]}

DRAFT TO REWRITE:
{draft}

Output ONLY the complete rewritten letter. No commentary, no labels."""


# ══════════════════════════════════════════════════════════════════════════════
#  1c. COLD DM GENERATION  (dashboard recruiter-finder tab)
# ══════════════════════════════════════════════════════════════════════════════

def generate_cold_dm(
    recruiter_name:         str,
    recruiter_title:        str,
    recruiter_company:      str,
    recruiter_linkedin_url: str,
    jd:                     str,
    profile:                dict,
) -> tuple[str, str]:
    """
    Generate a targeted cold LinkedIn DM to a specific recruiter about a job.
    Structure: greeting / company detail from JD / concrete win with metric /
               direct ask / sign-off.

    Returns (message_body, provider_used).
    """
    first  = recruiter_name.split()[0] if recruiter_name else "there"
    prompt = _build_cold_dm_prompt(first, recruiter_company, jd, profile)

    anthropic_key = profile.get("anthropic_api_key") or os.environ.get("ANTHROPIC_API_KEY", "")
    if anthropic_key:
        result = _call_claude(prompt, anthropic_key, max_tokens=220)
        if result:
            return result.strip(), "claude"

    gemini_key = profile.get("gemini_api_key") or os.environ.get("GEMINI_API_KEY", "")
    if gemini_key:
        result = _call_gemini(prompt, gemini_key, max_tokens=220)
        if result:
            return result.strip(), "gemini"

    # Template fallback
    skill       = profile.get("skills", ["software development"])[0]
    linkedin_url = profile.get("linkedin_url", "")
    msg = (
        f"Hi {first},\n\n"
        f"Came across the opening at {recruiter_company} — the scope of the role caught my attention.\n\n"
        f"I'm a {profile.get('degree', 'CS')} student with {skill} experience, "
        f"GPA {profile.get('gpa', '')} at {profile.get('university', '')}.\n\n"
        f"Would you have 15 minutes to chat, or point me to the right person?\n\n"
        f"— {profile['first_name']} {profile['last_name']} | {linkedin_url}"
    )
    return msg, "template"


def _build_cold_dm_prompt(
    first: str, company: str, jd: str, profile: dict
) -> str:
    linkedin_url = profile.get("linkedin_url", "")
    sign_off = f"— {profile['first_name']} {profile['last_name']} | {linkedin_url}"
    candidate_summary = (
        f"Name: {profile['first_name']} {profile['last_name']}\n"
        f"Degree: {profile.get('degree', '')} at {profile.get('university', '')}\n"
        f"GPA: {profile.get('gpa', '')}\n"
        f"Skills: {', '.join(profile.get('skills', []))}\n"
        f"Background: {profile.get('headline', '')}"
    )
    return f"""Write a cold LinkedIn DM from a student to a recruiter about a specific job opening.

RULES — non-negotiable:
- Max 5 sentences total (not counting the greeting line or sign-off)
- NO "I hope this message finds you well"
- NO "I wanted to reach out" or "I am reaching out"
- NO em dashes (—) anywhere in the body
- Short, direct sentences — zero filler or padding
- Every claim must be specific, not vague

EXACT STRUCTURE:
Line 1:  "Hi {first}," on its own line
Line 2:  One specific reason you care about {company} or this exact role —
         pull a real requirement or detail directly from the job description below.
Line 3:  One concrete win from the candidate's background that maps to the role.
         MUST include an actual number or metric (GPA, project scale, % improvement,
         users impacted, etc.). Use what is in the profile — GPA is always a fallback.
Line 4:  A direct ask: 15-minute conversation, or point me to the right person.
Sign-off: "{sign_off}"

CANDIDATE:
{candidate_summary}

JOB DESCRIPTION:
{jd[:1200]}

Output ONLY the message text. No labels, no commentary, no quotes around it."""


# ══════════════════════════════════════════════════════════════════════════════
#  2.  MATCH SCORING
#      Priority: Cohere semantic embeddings → Gemini LLM → Claude LLM → default
# ══════════════════════════════════════════════════════════════════════════════

def score_job_match(title: str, jd: str, profile: dict) -> tuple[int, str]:
    """
    Score how well this job matches the candidate profile (0-100).

    Returns (score, method_used)
    method_used is one of: "embeddings", "gemini", "claude", "keyword", "default"

    Embedding-based scoring is more accurate and consistent than LLM scoring
    because it measures semantic similarity rather than asking a model to guess.
    """
    if not jd:
        return 70, "default"

    # Build candidate representation text
    candidate_text = (
        f"{profile.get('degree', '')}. "
        f"Skills: {', '.join(profile.get('skills', []))}. "
        f"{profile.get('headline', '')}. "
        f"GPA: {profile.get('gpa', '')}. "
        f"Experience: {profile.get('years_experience', '0')} years."
    )
    job_text = f"{title}. {jd[:1000]}"

    # Try Cohere embeddings first (most accurate, free tier)
    cohere_key = profile.get("cohere_api_key") or os.environ.get("COHERE_API_KEY", "")
    if cohere_key:
        score = _score_with_embeddings(candidate_text, job_text, cohere_key)
        if score is not None:
            return score, "embeddings"

    # Fall back to Gemini LLM scoring
    gemini_key = profile.get("gemini_api_key") or os.environ.get("GEMINI_API_KEY", "")
    if gemini_key:
        score = _score_with_llm(title, jd, profile, gemini_key, provider="gemini")
        if score is not None:
            return score, "gemini"

    # Fall back to Claude
    anthropic_key = profile.get("anthropic_api_key") or os.environ.get("ANTHROPIC_API_KEY", "")
    if anthropic_key:
        score = _score_with_llm(title, jd, profile, anthropic_key, provider="claude")
        if score is not None:
            return score, "claude"

    # Keyword-based fallback (no API needed)
    score = _score_with_keywords(jd, profile)
    return score, "keyword"


def _score_with_embeddings(
    candidate_text: str, job_text: str, cohere_key: str
) -> Optional[int]:
    """
    Compute cosine similarity between candidate and job embeddings.
    Scales to 0-100. Cached per text hash.
    """
    try:
        c_emb = _get_cohere_embedding(candidate_text, cohere_key)
        j_emb = _get_cohere_embedding(job_text, cohere_key)
        if c_emb is None or j_emb is None:
            return None

        # Cosine similarity
        dot   = sum(a * b for a, b in zip(c_emb, j_emb))
        mag_c = sum(a * a for a in c_emb) ** 0.5
        mag_j = sum(b * b for b in j_emb) ** 0.5
        if mag_c == 0 or mag_j == 0:
            return None
        similarity = dot / (mag_c * mag_j)

        # Cosine similarity is roughly 0.3-0.95 for real text pairs
        # Scale to 0-100 with a reasonable range
        scaled = int((similarity - 0.2) / 0.75 * 100)
        return max(0, min(100, scaled))

    except Exception as e:
        print(f"   Embedding scoring error: {e}")
        return None


def _get_cohere_embedding(text: str, api_key: str) -> Optional[list[float]]:
    """Get Cohere embedding for text. Cached in memory."""
    key = _hash(text)
    if key in _embedding_cache:
        return _embedding_cache[key]
    try:
        resp = requests.post(
            "https://api.cohere.ai/v1/embed",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={
                "texts": [text[:2048]],  # Cohere max input
                "model": "embed-english-v3.0",
                "input_type": "search_query",
            },
            timeout=15,
        )
        data = resp.json()
        embedding = data["embeddings"][0]
        _embedding_cache[key] = embedding
        return embedding
    except Exception as e:
        print(f"   Cohere embedding error: {e}")
        return None


def _score_with_llm(
    title: str, jd: str, profile: dict, api_key: str, provider: str
) -> Optional[int]:
    """Ask an LLM to rate the match. Returns int or None."""
    prompt = (
        f"Rate how well this candidate matches this job on a scale of 0 to 100.\n"
        f"Reply with ONLY a single integer. No explanation.\n\n"
        f"CANDIDATE: {profile.get('degree')}, "
        f"skills: {', '.join(profile.get('skills', []))}, "
        f"GPA: {profile.get('gpa')}\n"
        f"JOB: {title}\n"
        f"DESCRIPTION: {jd[:600]}"
    )
    if provider == "gemini":
        raw = _call_gemini(prompt, api_key, max_tokens=10)
    else:
        raw = _call_claude(prompt, api_key, max_tokens=10)
    try:
        return max(0, min(100, int("".join(filter(str.isdigit, raw)))))
    except Exception:
        return None


def _score_with_keywords(jd: str, profile: dict) -> int:
    """
    Simple keyword overlap scoring — no API needed.
    Counts how many of the candidate's skills appear in the JD.
    """
    jd_lower = jd.lower()
    skills   = profile.get("skills", [])
    if not skills:
        return 50
    matches = sum(1 for s in skills if s.lower() in jd_lower)
    ratio   = matches / len(skills)
    # Scale: 0 matches = 30, all matches = 90
    return int(30 + ratio * 60)


# ══════════════════════════════════════════════════════════════════════════════
#  3.  COMPANY RESEARCH  (Tavily)
#      Called before cover letter generation to get recent company intel
# ══════════════════════════════════════════════════════════════════════════════

def research_company(company: str, profile: dict) -> str:
    """
    Gather multi-angle intelligence about a company using three Tavily searches
    (news, culture reviews, tech stack), then synthesize with Perplexity →
    Claude → Gemini → raw context fallback.

    Returns a short summary string to inject into the cover letter prompt.
    Cached per company name — only one research run per company per session.
    """
    if not company or company.lower() in ("unknown", "unknown company"):
        return ""

    cache_key = company.lower().strip()
    if cache_key in _company_cache:
        return _company_cache[cache_key]

    tavily_key = profile.get("tavily_api_key") or os.environ.get("TAVILY_API_KEY", "")
    if not tavily_key:
        _company_cache[cache_key] = ""
        return ""

    # Step 1 — gather raw facts with three targeted Tavily searches
    news    = search_tavily(f"{company} news funding layoffs 2026",      max_results=3)
    reviews = search_tavily(f"{company} glassdoor reviews culture 2026", max_results=2)
    stack   = search_tavily(f"{company} tech stack engineering blog",    max_results=2)

    all_results = news + reviews + stack
    if not all_results:
        _company_cache[cache_key] = ""
        return ""

    # Step 2 — synthesize with an LLM (Perplexity → Claude → Gemini → raw)
    context = format_tavily_results(all_results, max_chars=800)
    summary = _synthesize_company_intel(company, context, profile)

    _company_cache[cache_key] = summary
    if summary:
        print(f"   🔍 Company intel: {company} ({len(summary)} chars)")
    return summary


def _synthesize_company_intel(company: str, context: str, profile: dict) -> str:
    """Synthesize raw Tavily facts into a concise company summary."""
    if not context:
        return ""

    prompt = (
        f"Summarize the following recent information about {company} in 3-4 sentences. "
        f"Focus on: culture, recent news, tech stack, and internship program if mentioned. "
        f"Be factual and concise — this will be injected into a cover letter.\n\n"
        f"SOURCES:\n{context}"
    )

    # Try Perplexity first (real-time company info)
    perplexity_key = profile.get("perplexity_api_key") or os.environ.get("PERPLEXITY_API_KEY", "")
    if perplexity_key:
        result = _call_perplexity(prompt, perplexity_key, max_tokens=150)
        if result:
            return result

    # Fall back to Claude
    anthropic_key = profile.get("anthropic_api_key") or os.environ.get("ANTHROPIC_API_KEY", "")
    if anthropic_key:
        result = _call_claude(prompt, anthropic_key, max_tokens=150)
        if result:
            return result

    # Fall back to Gemini
    gemini_key = profile.get("gemini_api_key") or os.environ.get("GEMINI_API_KEY", "")
    if gemini_key:
        result = _call_gemini(prompt, gemini_key, max_tokens=150)
        if result:
            return result

    # No LLM available — return raw context
    return context[:500]


def fetch_job_description(url: str) -> str:
    """
    Fetch the full job description for a URL using Tavily raw content extraction.
    Called in the discovery pipeline for any job where description is null.
    Returns the raw page content, or "" if unavailable.
    """
    if not url:
        return ""
    client = _get_tavily_client()
    if client is None:
        return ""
    try:
        response = client.search(
            query=url,
            max_results=1,
            search_depth="advanced",
            include_raw_content=True,
        )
        results = response.get("results", [])
        if results:
            return results[0].get("raw_content", "") or results[0].get("content", "")
        return ""
    except Exception as e:
        print(f"   fetch_job_description error ({url[:60]}): {e}")
        return ""


def get_recruiter_context(recruiter_name: str, company: str) -> str:
    """
    Search for recent activity about a recruiter before generating a cold DM,
    so the message can reference something specific about them.
    Returns a short context string (≤300 chars), or "".
    """
    if not recruiter_name or not company:
        return ""
    results = search_tavily(
        f"{recruiter_name} {company} LinkedIn hiring",
        max_results=2,
    )
    if results:
        return (results[0].get("content") or "")[:300]
    return ""


# ══════════════════════════════════════════════════════════════════════════════
#  4.  SKILL EXTRACTION  (HuggingFace NER)
#      Extracts skills and requirements from job descriptions automatically
# ══════════════════════════════════════════════════════════════════════════════

def extract_required_skills(jd: str, profile: dict) -> list[str]:
    """
    Extract technical skills and requirements from a job description
    using HuggingFace's hosted inference API (bert-base-NER + skill heuristics).

    Returns a list of extracted skill strings.
    Cached per JD hash.

    Falls back to regex-based extraction if HF API is unavailable.
    """
    if not jd:
        return []

    cache_key = _hash(jd[:500])
    if cache_key in _ner_cache:
        return _ner_cache[cache_key]

    hf_key = profile.get("huggingface_api_key") or os.environ.get("HUGGINGFACE_API_KEY", "")

    skills = []
    if hf_key:
        skills = _extract_with_hf_ner(jd, hf_key)

    if not skills:
        # Fallback: pattern-based extraction (no API needed)
        skills = _extract_skills_regex(jd)

    _ner_cache[cache_key] = skills
    return skills


def _extract_with_hf_ner(jd: str, api_key: str) -> list[str]:
    """
    Use HuggingFace's token classification pipeline to extract entities.
    We use Jean-Baptiste/roberta-large-ner-english which is better at
    technical terms than bert-base-NER for this use case.
    """
    try:
        # Truncate to avoid HF input limits
        text = jd[:512]
        resp = requests.post(
            "https://api-inference.huggingface.co/models/Jean-Baptiste/roberta-large-ner-english",
            headers={"Authorization": f"Bearer {api_key}"},
            json={"inputs": text},
            timeout=20,
        )

        if resp.status_code == 503:
            # Model is loading — wait and retry once
            print("   ⏳ HuggingFace model loading, waiting 8s…")
            time.sleep(8)
            resp = requests.post(
                "https://api-inference.huggingface.co/models/Jean-Baptiste/roberta-large-ner-english",
                headers={"Authorization": f"Bearer {api_key}"},
                json={"inputs": text},
                timeout=20,
            )

        entities = resp.json()
        if not isinstance(entities, list):
            return []

        # Extract MISC and ORG entities — these tend to be tech names
        extracted = set()
        for ent in entities:
            if isinstance(ent, dict):
                word  = ent.get("word", "").replace("##", "").strip()
                label = ent.get("entity_group", ent.get("entity", ""))
                score = ent.get("score", 0)
                # Only keep high-confidence, meaningful tokens
                if (
                    score > 0.85
                    and len(word) > 1
                    and label in ("MISC", "ORG", "PER")
                    and word.lower() not in _COMMON_WORDS
                ):
                    extracted.add(word)

        # Supplement with regex extraction for tech terms NER often misses
        regex_skills = set(_extract_skills_regex(jd))
        combined = list(extracted | regex_skills)
        return combined[:20]   # Cap at 20

    except Exception as e:
        print(f"   HuggingFace NER error: {e}")
        return []


def _extract_skills_regex(jd: str) -> list[str]:
    """
    Regex + dictionary-based skill extraction.
    Scans for known tech keywords and requirements patterns.
    No API needed.
    """
    import re

    # Comprehensive tech skill dictionary
    TECH_SKILLS = {
        # Languages
        "Python", "JavaScript", "TypeScript", "Java", "C++", "C#", "Go", "Rust",
        "Ruby", "Swift", "Kotlin", "R", "Scala", "PHP", "Dart", "MATLAB",
        # Frontend
        "React", "Vue", "Angular", "Next.js", "Svelte", "HTML", "CSS", "Tailwind",
        "Redux", "GraphQL", "REST", "WebSockets",
        # Backend
        "Node.js", "Django", "FastAPI", "Flask", "Spring", "Rails", "Express",
        "gRPC", "Kafka", "RabbitMQ",
        # Data / ML
        "TensorFlow", "PyTorch", "scikit-learn", "Pandas", "NumPy", "Spark",
        "Hadoop", "dbt", "Airflow", "MLflow", "HuggingFace",
        # Databases
        "PostgreSQL", "MySQL", "MongoDB", "Redis", "Elasticsearch", "DynamoDB",
        "Cassandra", "SQLite", "Supabase", "Firebase",
        # Cloud / DevOps
        "AWS", "GCP", "Azure", "Docker", "Kubernetes", "Terraform", "CI/CD",
        "GitHub Actions", "Jenkins", "Linux", "Bash",
        # Tools
        "Git", "Jira", "Figma", "Postman", "VS Code",
        # Concepts
        "machine learning", "deep learning", "data structures", "algorithms",
        "system design", "microservices", "agile", "scrum",
    }

    jd_lower = jd.lower()
    found = []
    for skill in TECH_SKILLS:
        if skill.lower() in jd_lower:
            found.append(skill)

    # Also extract year-of-experience patterns like "2+ years of Python"
    exp_pattern = re.findall(
        r"(\d+\+?\s+years?\s+(?:of\s+)?(?:experience\s+(?:with|in)\s+)?(\w+))",
        jd_lower,
    )
    for _, tech in exp_pattern:
        if len(tech) > 2 and tech not in _COMMON_WORDS:
            found.append(tech.title())

    return list(set(found))


def skill_gap_analysis(jd_skills: list[str], profile: dict) -> dict:
    """
    Compare extracted JD skills against candidate's profile skills.
    Returns:
      {
        "matching": [...],    # skills candidate has that JD wants
        "missing":  [...],    # skills JD wants that candidate doesn't have
        "match_pct": 0-100,
      }
    """
    candidate_skills = {s.lower() for s in profile.get("skills", [])}
    jd_lower         = {s.lower() for s in jd_skills}

    matching = [s for s in jd_skills if s.lower() in candidate_skills]
    missing  = [s for s in jd_skills if s.lower() not in candidate_skills]
    pct      = int(len(matching) / len(jd_skills) * 100) if jd_skills else 50

    return {
        "matching":  matching,
        "missing":   missing,
        "match_pct": pct,
    }


# Common English words to exclude from NER results
_COMMON_WORDS = {
    "the", "and", "for", "with", "that", "this", "from", "you", "are",
    "will", "have", "our", "your", "work", "team", "role", "job", "we",
    "be", "in", "of", "to", "a", "an", "is", "it", "as", "at", "by",
    "or", "on", "do", "if", "my", "so", "up", "us", "no", "was", "not",
    "but", "has", "had", "him", "his", "her", "she", "they", "their",
    "what", "when", "who", "how", "can", "all", "also", "more", "about",
    "than", "into", "over", "such", "well", "only", "both", "during",
    "including", "across", "experience", "years", "ability", "strong",
    "skills", "knowledge", "understanding", "using", "within", "between",
}


# ══════════════════════════════════════════════════════════════════════════════
#  Low-level API callers
# ══════════════════════════════════════════════════════════════════════════════

def _call_perplexity(prompt: str, api_key: str, max_tokens: int = 200) -> str:
    if not api_key:
        return ""
    try:
        resp = requests.post(
            "https://api.perplexity.ai/chat/completions",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={
                "model": "sonar",
                "messages": [{"role": "user", "content": prompt}],
                "max_tokens": max_tokens,
            },
            timeout=20,
        )
        resp.raise_for_status()
        return resp.json()["choices"][0]["message"]["content"].strip()
    except Exception as e:
        print(f"   Perplexity error: {e}")
        return ""


def _call_claude(prompt: str, api_key: str, max_tokens: int = 500) -> str:
    if not api_key:
        return ""
    try:
        resp = requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            json={
                "model": "claude-haiku-4-5-20251001",
                "max_tokens": max_tokens,
                "messages": [{"role": "user", "content": prompt}],
            },
            timeout=20,
        )
        resp.raise_for_status()
        return resp.json()["content"][0]["text"].strip()
    except Exception as e:
        print(f"   Claude error: {e}")
        return ""


def _call_gemini(prompt: str, api_key: str, max_tokens: int = 500) -> str:
    if not api_key:
        return ""
    try:
        resp = requests.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"gemini-2.0-flash:generateContent?key={api_key}",
            headers={"Content-Type": "application/json"},
            json={
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {
                    "maxOutputTokens": max_tokens,
                    "temperature": 0.7,
                },
            },
            timeout=20,
        )
        resp.raise_for_status()
        data = resp.json()
        return (
            data["candidates"][0]["content"]["parts"][0]["text"].strip()
        )
    except Exception as e:
        print(f"   Gemini error: {e}")
        return ""


# ══════════════════════════════════════════════════════════════════════════════
#  Public helper used by test files — wraps everything together
# ══════════════════════════════════════════════════════════════════════════════

def enrich_and_score_job(
    title: str,
    company: str,
    jd: str,
    profile: dict,
) -> dict:
    """
    Run the full AI enrichment pipeline for one job. Called once per job
    before deciding whether to apply and before generating the cover letter.

    Returns:
    {
      "score":          int,        # 0-100 match score
      "score_method":   str,        # which method produced the score
      "jd_skills":      list[str],  # skills extracted from JD
      "skill_gap":      dict,       # matching / missing / match_pct
      "company_intel":  str,        # Tavily company summary
      "cover_letter":   str,        # full cover letter text
      "cl_provider":    str,        # which provider wrote the letter
    }
    """
    print(f"   🤖 Enriching: {title} @ {company}")

    # 1. Extract JD skills (HuggingFace NER)
    jd_skills = extract_required_skills(jd, profile)
    gap       = skill_gap_analysis(jd_skills, profile)
    if jd_skills:
        print(f"   📋 JD skills: {', '.join(jd_skills[:8])}{'...' if len(jd_skills) > 8 else ''}")
        print(f"   ✅ Matching: {len(gap['matching'])}  ❌ Missing: {len(gap['missing'])}")

    # 2. Score the match (Cohere embeddings preferred)
    score, score_method = score_job_match(title, jd, profile)
    print(f"   🎯 Score: {score}/100 (via {score_method})")

    # 3. Research the company (Tavily)
    company_intel = research_company(company, profile)

    # 4. Generate cover letter (Claude → Gemini → template)
    cover_letter, cl_provider = generate_cover_letter(
        title, company, jd, profile, company_intel=company_intel
    )
    print(f"   📄 Cover letter: {cl_provider}")

    return {
        "score":         score,
        "score_method":  score_method,
        "jd_skills":     jd_skills,
        "skill_gap":     gap,
        "company_intel": company_intel,
        "cover_letter":  cover_letter,
        "cl_provider":   cl_provider,
    }
