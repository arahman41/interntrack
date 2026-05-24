# InternTrack

A job search automation platform that scrapes live listings across multiple job boards, extracts company intelligence, ranks roles against your resume, and tracks your pipeline — all through a single FastAPI backend.

**First run result: 58 live roles scraped and ranked in one session.**

---

## Features

- **Multi-board scraping** — LinkedIn, Handshake, Indeed, Wellfound, USAJobs, GitHub Jobs, Dice, Glassdoor, RemoteOK, WeWorkRemotely, AIJobs
- **Semantic job ranking** — Cohere embeddings match job descriptions against your resume; configurable minimum score threshold
- **Company intelligence** — Tavily search API pulls live company context injected into cover letters
- **AI cover letters** — Claude → Gemini → HuggingFace fallback chain generates humanized, role-specific cover letters
- **Recruiter cold DMs** — auto-generates personalized LinkedIn outreach messages
- **Auto-apply** — Playwright drives Easy Apply, Greenhouse, and Lever flows (disabled by default via `SUBMIT_APPLICATIONS=False`)
- **Kanban dashboard** — single-file `dashboard.html` connects to the live API; no build step
- **Duplicate prevention** — jobs deduplicated by `external_id`; only new records inserted on each run

---

## Tech Stack

| Layer | Technology |
|-------|-----------|
| Backend API | FastAPI + Uvicorn |
| Database | PostgreSQL via SQLAlchemy ORM |
| Browser automation | Playwright (Chromium, headless) |
| AI — cover letters | Anthropic Claude API |
| AI — fallback | Google Gemini |
| Semantic ranking | Cohere embeddings |
| Company research | Tavily Search API |
| Skill extraction | HuggingFace Inference API |
| Auth | API key (`X-API-Key` header) |

---

## Architecture

```
┌──────────────────────────────────────────────────────────────┐
│  Scrapers / Playwright tests                                 │
│  scraper_*.py  test_linkedin.py  test_handshake.py           │
│       │  POST /automation/record after each job              │
│       ▼                                                      │
│  FastAPI  (main.py + routers.py + auth.py)                   │
│       │  Pydantic validation (schemas.py)                    │
│       │  SQLAlchemy ORM                                      │
│       ▼                                                      │
│  PostgreSQL                                                  │
│  candidates · jobs · applications · cover_letters            │
│  pipeline_events · recruiters · recruiter_outreach           │
│       ▲                                                      │
│  dashboard.html  →  GET /stats, /applications, /discover     │
│                                                              │
│  ai_services.py  (Claude → Gemini → HuggingFace chain)       │
│  recruiter_outreach.py  (LinkedIn DM automation)             │
└──────────────────────────────────────────────────────────────┘
```

---

## Project Structure

```
interntrack/
├── main.py                 ← FastAPI app, CORS, lifespan
├── routers.py              ← All API routes
├── schemas.py              ← Pydantic request/response models
├── auth.py                 ← API key middleware
├── conftest.py             ← Candidate profile config, pytest fixtures
├── ai_services.py          ← Cover letter + ranking AI pipeline
├── elements.py             ← Browser selectors (3-tier + Claude Vision)
├── discover.py             ← Discovery orchestration endpoint
├── recruiter_outreach.py   ← LinkedIn DM automation
├── migrate.py              ← Database migration helper
├── setup_candidate.py      ← One-time profile creation script
│
├── test_linkedin.py        ← LinkedIn scraping + Easy Apply
├── test_handshake.py       ← Handshake scraping + apply
│
├── scraper_github.py       ← GitHub Jobs scraper
├── scraper_usajobs.py      ← USAJobs API scraper
├── scraper_indeed.py
├── scraper_wellfound.py
├── scraper_dice.py
├── scraper_glassdoor.py
├── scraper_remoteok.py
├── scraper_weworkremotely.py
├── scraper_aijobs.py
├── scraper_builtin.py
│
├── dashboard.html          ← Live dashboard (open in browser, no build)
├── requirements.txt
├── .env.example            ← Copy to .env and fill in
│
└── database/
    ├── db.py               ← SQLAlchemy engine + session factory
    └── models.py           ← ORM table definitions
```

---

## Setup

### 1. PostgreSQL

Create the database:

```sql
CREATE DATABASE interntrack;
```

### 2. Environment variables

```bash
cp .env.example .env
# Edit .env — fill in DATABASE_URL, API_KEY, and any AI provider keys
```

### 3. Python dependencies

```bash
pip install -r requirements.txt
playwright install chromium
```

### 4. Start the API

```bash
uvicorn main:app --reload --port 8000
```

Tables are created automatically on first start. Swagger UI: `http://localhost:8000/docs`

### 5. Create your candidate profile

Edit the env vars in `.env` (`FIRST_NAME`, `SKILLS`, `RESUME_PATH`, etc.), then:

```bash
python setup_candidate.py
```

### 6. Run discovery

```bash
# Scrape all job boards and save to DB
python -m pytest test_linkedin.py test_handshake.py -v -s

# Or trigger via API
curl -X POST http://localhost:8000/discover \
  -H "X-API-Key: YOUR_API_KEY"
```

### 7. View your dashboard

Open `dashboard.html` in any browser — it reads from `http://localhost:8000`.

---

## Key API Endpoints

| Method | Endpoint | Purpose |
|--------|----------|---------|
| `POST` | `/candidates` | Create candidate profile |
| `GET` | `/stats?candidate_id=1` | Dashboard stats |
| `GET` | `/applications?candidate_id=1` | All tracked applications |
| `PATCH` | `/applications/{id}` | Update application status |
| `POST` | `/applications/{id}/events` | Log interview / offer / rejection |
| `POST` | `/automation/record` | Scrapers post discovered jobs here |
| `POST` | `/discover` | Trigger full discovery run |
| `GET` | `/docs` | Interactive Swagger UI |

---

## Environment Variables

See `.env.example` for the full list with instructions. Key variables:

| Variable | Required | Description |
|----------|----------|-------------|
| `DATABASE_URL` | Yes | PostgreSQL connection string |
| `API_KEY` | Yes | Protects all API endpoints (generate with `secrets.token_hex(32)`) |
| `ANTHROPIC_API_KEY` | Optional | Cover letter generation (Claude) |
| `GEMINI_API_KEY` | Optional | Cover letter fallback |
| `COHERE_API_KEY` | Optional | Semantic resume-to-job ranking |
| `TAVILY_API_KEY` | Optional | Live company intelligence |
| `HUGGINGFACE_API_KEY` | Optional | Skill extraction |
| `LINKEDIN_EMAIL` / `LINKEDIN_PASSWORD` | Optional | LinkedIn scraping + apply |
| `HANDSHAKE_EMAIL` / `HANDSHAKE_PASSWORD` | Optional | Handshake scraping |
| `SUBMIT_APPLICATIONS` | No | Set `True` to enable auto-apply (default: `False`) |

The system degrades gracefully — it works with any subset of AI keys.

---

## Results

On first run against LinkedIn and Handshake:

- **58 live roles** scraped and stored in a single session
- Roles ranked by semantic similarity to the candidate's resume
- Duplicates automatically skipped on subsequent runs

---

## Important Notes

- `SUBMIT_APPLICATIONS` defaults to `False` — no applications are submitted unless you explicitly enable it
- All automation runs headless (`headless=True`)
- CPT/OPT candidates: application questions are answered as authorized to work in the US, no sponsorship required, start date June 2026 — edit `conftest.py` to change these
- Never commit your `.env` file — it is in `.gitignore`
