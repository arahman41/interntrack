"""
main.py — FastAPI application entrypoint.

Start:
  uvicorn main:app --reload --port 8000

Swagger docs: http://localhost:8000/docs  (public — key entry in top-right lock icon)
ReDoc:        http://localhost:8000/redoc
Health check: http://localhost:8000/health  (no auth required)
"""

import os
from dotenv import load_dotenv

# Load .env FIRST before anything reads os.environ
load_dotenv()

from fastapi import FastAPI, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.utils import get_openapi
from contextlib import asynccontextmanager

from database.db import init_db
from routers import router
from auth import verify_api_key


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="InternTrack API",
    description=(
        "Backend API for InternTrack.\n\n"
        "**Authentication:** All endpoints except `/health` require an `X-API-Key` header.\n"
        "Click the 🔒 **Authorize** button and enter your API key to use Swagger UI."
    ),
    version="3.1.0",
    lifespan=lifespan,
    swagger_ui_parameters={"persistAuthorization": True},
)


def custom_openapi():
    if app.openapi_schema:
        return app.openapi_schema
    schema = get_openapi(
        title=app.title,
        version=app.version,
        description=app.description,
        routes=app.routes,
    )
    schema["components"]["securitySchemes"] = {
        "ApiKeyAuth": {"type": "apiKey", "in": "header", "name": "X-API-Key"}
    }
    for path in schema.get("paths", {}).values():
        for op in path.values():
            op.setdefault("security", [{"ApiKeyAuth": []}])
    app.openapi_schema = schema
    return schema

app.openapi = custom_openapi

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:8000",
        "http://127.0.0.1:8000",
        "http://localhost:3000",   # in case a dev frontend runs on :3000
        "null",                    # file:// origin used by dashboard.html opened locally
    ],
    allow_credentials=False,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "X-API-Key"],
)

# All routes protected — verify_api_key runs on every request via dependency
app.include_router(router, dependencies=[Depends(verify_api_key)])


@app.get("/", tags=["Health"], include_in_schema=False)
def root():
    return {"service": "InternTrack API", "version": "3.1.0", "docs": "/docs"}


@app.get("/health", tags=["Health"])
def health():
    """Public health check — no API key required."""
    return {"status": "ok"}
