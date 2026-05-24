"""
auth.py — API key authentication for InternTrack.

How it works:
  - A secret API key is generated once and stored in your .env as API_KEY
  - Every request must include the header:  X-API-Key: <your key>
  - /health and /docs are public (no key needed)
  - Everything else requires the key

Generating a key:
  python -c "import secrets; print(secrets.token_hex(32))"
  Then add to .env:  API_KEY=<that output>
"""

import os
import secrets
from fastapi import HTTPException, Security, status
from fastapi.security import APIKeyHeader

# Header scheme — clients send:  X-API-Key: abc123...
API_KEY_HEADER = APIKeyHeader(name="X-API-Key", auto_error=False)

# Loaded once at startup from environment
_API_KEY: str = os.environ.get("API_KEY", "")


def get_api_key() -> str:
    """Return the configured API key, raising clearly if not set."""
    if not _API_KEY:
        raise RuntimeError(
            "API_KEY environment variable is not set. "
            "Generate one with:  python -c \"import secrets; print(secrets.token_hex(32))\"\n"
            "Then add it to your .env file as:  API_KEY=<value>"
        )
    return _API_KEY


def verify_api_key(api_key_header: str = Security(API_KEY_HEADER)) -> str:
    """
    FastAPI dependency — inject with Depends(verify_api_key).
    Raises 401 if the key is missing or wrong.
    Returns the validated key string on success.
    """
    expected = get_api_key()

    if not api_key_header:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing API key. Include header:  X-API-Key: <your key>",
            headers={"WWW-Authenticate": "ApiKey"},
        )

    # Use constant-time comparison to prevent timing attacks
    if not secrets.compare_digest(api_key_header.strip(), expected):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid API key.",
        )

    return api_key_header
