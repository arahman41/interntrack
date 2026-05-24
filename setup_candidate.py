"""
setup_candidate.py — Run this ONCE before running the automation tests.
It creates your candidate profile in the database and prints your candidate_id.

Run: python setup_candidate.py
"""

import os
import requests
from dotenv import load_dotenv
from conftest import PROFILE

load_dotenv()
API = PROFILE["api_base_url"]
API_KEY = os.getenv("API_KEY", "")
HEADERS = {"X-API-Key": API_KEY}

payload = {
    "first_name":        PROFILE["first_name"],
    "last_name":         PROFILE["last_name"],
    "email":             PROFILE["email"],
    "phone":             PROFILE["phone"],
    "linkedin_url":      PROFILE["linkedin_url"],
    "portfolio_url":     PROFILE.get("portfolio_url", ""),
    "university":        PROFILE["university"],
    "degree":            PROFILE["degree"],
    "gpa":               PROFILE["gpa"],
    "grad_month":        PROFILE["grad_month"],
    "grad_year":         PROFILE["grad_year"],
    "skills":            PROFILE["skills"],
    "headline":          PROFILE["headline"],
    "resume_path":       PROFILE["resume_path"],
    "search_queries":    PROFILE["search_queries"],
    "keyword_blocklist": PROFILE["keyword_blocklist"],
    "keyword_allowlist": PROFILE["keyword_allowlist"],
    "min_match_score":   PROFILE["min_match_score"],
}

if __name__ == "__main__":
    print(f"Connecting to API at {API}...")
    resp = requests.post(f"{API}/candidates", json=payload, headers=HEADERS)

    if resp.status_code == 201:
        data = resp.json()
        print(f"\n✅ Candidate created successfully!")
        print(f"   Name: {data['first_name']} {data['last_name']}")
        print(f"   ID:   {data['id']}")
        print(f"\n👉 Set CANDIDATE_ID={data['id']} in your .env")
    elif resp.status_code == 400 and "already exists" in resp.text:
        print("⚠️  Candidate already exists. Fetching existing ID...")
        print("   Check the database or GET /candidates/{id} manually.")
    else:
        print(f"❌ Error {resp.status_code}: {resp.text}")
