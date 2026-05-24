# 🛠️ Complete Setup Guide — PostgreSQL + InternTrack API

Follow these steps in order. Each section tells you exactly what to run and what you should see.

---

## Step 1 — Install PostgreSQL

### Download
Go to https://www.postgresql.org/download/windows/ and download the installer for the latest version (16 or 17).

Run the installer. When it asks:
- **Password for superuser**: choose something you'll remember — this is your `postgres` user password
- **Port**: leave as `5432`
- **Locale**: leave as default
- Check **Stack Builder** can be unchecked — you don't need it

### Verify the install
Open a new PowerShell window and run:
```powershell
psql --version
```
You should see something like: `psql (PostgreSQL) 16.x`

If it says "not recognized", PostgreSQL isn't in your PATH. Fix it:
1. Search Windows for "Environment Variables"
2. Under System Variables → Path → Edit → New
3. Add: `C:\Program Files\PostgreSQL\16\bin` (adjust version number)
4. Click OK, close and reopen PowerShell

---

## Step 2 — Create the Database

Open PowerShell and connect to PostgreSQL:
```powershell
psql -U postgres
```
It will ask for the password you set during install. Type it (you won't see characters) and press Enter.

You should see the `postgres=#` prompt. Now run:
```sql
CREATE DATABASE interntrack;
```
You should see: `CREATE DATABASE`

Verify it exists:
```sql
\l
```
You'll see a list of databases. `interntrack` should be in there.

Exit psql:
```sql
\q
```

---

## Step 3 — Install Python dependencies

Navigate to your project folder in PowerShell:
```powershell
cd C:\path\to\interntrack_v3
```

Install everything:
```powershell
python -m pip install -r requirements.txt
python -m playwright install chromium
```

---

## Step 4 — Configure your .env file

Copy the example:
```powershell
copy .env.example .env
```

Open `.env` in any text editor (Notepad, VS Code, etc.) and fill in:

**DATABASE_URL** — use the password you set during PostgreSQL install:
```
DATABASE_URL=postgresql://postgres:yourpassword@localhost:5432/interntrack
```

**API_KEY** — generate a secure random key:
```powershell
python -c "import secrets; print(secrets.token_hex(32))"
```
Copy the output and paste it as:
```
API_KEY=abc123def456...  (whatever was printed)
```
Keep this safe — you'll need it to use the dashboard and run the tests.

**ANTHROPIC_API_KEY** — get one at https://console.anthropic.com (free tier available):
```
ANTHROPIC_API_KEY=sk-ant-...
```

Fill in the rest of your personal info, credentials, and resume path.

---

## Step 5 — Start the API

```powershell
uvicorn main:app --reload --port 8000
```

You should see:
```
INFO:     Started server process
INFO:     Waiting for application startup.
✅ Database tables created.
INFO:     Application startup complete.
INFO:     Uvicorn running on http://127.0.0.1:8000
```

**The `--reload` flag** means the server restarts automatically when you edit files. Good for development.

Leave this terminal open. Open a new terminal for the next steps.

### Verify the API is running
Open your browser and go to: http://localhost:8000/health

You should see: `{"status":"ok"}`

### Explore the Swagger docs
Go to: http://localhost:8000/docs

You'll see all the API endpoints listed. To use them:
1. Click the green **Authorize** button (top right)
2. Enter your API_KEY from .env
3. Click Authorize, then Close
4. Now you can click any endpoint and try it out

---

## Step 6 — Create your candidate profile

Run the setup script:
```powershell
python setup_candidate.py
```

You should see:
```
Connecting to API at http://localhost:8000...
✅ Candidate created successfully!
   Name: Your Name
   ID:   1
👉 Update PROFILE['candidate_id'] = 1 in conftest.py
```

If you see a 403 error, your API_KEY in .env doesn't match what the server loaded.
Restart the server and try again.

The candidate ID is almost always 1 on a fresh database. Open `.env` and confirm:
```
CANDIDATE_ID=1
```

---

## Step 7 — Test the API manually

In Swagger (http://localhost:8000/docs), try the stats endpoint:
1. Click `GET /stats`
2. Click **Try it out**
3. Enter `candidate_id: 1`
4. Click **Execute**

You should get back:
```json
{
  "total": 0,
  "applied": 0,
  ...
}
```
All zeros is correct — you haven't run the automation yet.

---

## Step 8 — Open the dashboard

Open `dashboard.html` in your browser (just double-click the file).

In the Settings tab:
- API Base URL: `http://localhost:8000`
- API Key: paste your API_KEY from .env
- Candidate ID: 1

Click **Test Connection & Reload**. The dot in the sidebar should turn green.

---

## Step 9 — Run the automation

```powershell
# LinkedIn only (recommended for first test run)
python -m pytest test_linkedin.py -v -s

# Both platforms
python -m pytest test_linkedin.py test_handshake.py -v -s
```

The browser will open automatically. If you didn't set `LINKEDIN_EMAIL` / `LINKEDIN_PASSWORD`,
you'll be prompted to log in manually then press Enter.

Watch the terminal — you'll see output like:
```
🔎 LinkedIn: 'software engineering internship'
   Found 18 cards

▶  Software Engineer Intern @ Stripe
   🎯 Score: 88/100
   📄 Cover letter inserted
   🔍 DRY RUN → Stripe (submit_applications=False)
```

When you're happy with how it's filling forms, set `submit_applications=True` in `.env`:
```
SUBMIT_APPLICATIONS=true
```
And update conftest.py to read it:
```python
"submit_applications": os.environ.get("SUBMIT_APPLICATIONS", "false").lower() == "true",
```

---

## Troubleshooting

**`psycopg2.OperationalError: could not connect to server`**
→ PostgreSQL isn't running. Open Services (Windows+R → `services.msc`) and start "postgresql-x64-16"
  Or run: `pg_ctl start` in the PostgreSQL bin directory

**`RuntimeError: API_KEY environment variable is not set`**
→ Your .env file isn't being loaded. Make sure .env is in the same folder as main.py and contains `API_KEY=...`

**`403 Forbidden` on API calls**
→ The key in your request doesn't match `API_KEY` in .env. Regenerate and update both places.

**Playwright browser doesn't open**
→ Run `python -m playwright install chromium` again

**`Module not found: database`**
→ Make sure you're running commands from inside the `interntrack_v3/` folder

**Tables not created on startup**
→ Check the uvicorn terminal for errors. Usually means the DATABASE_URL is wrong.
  Test your connection: `psql postgresql://postgres:yourpassword@localhost:5432/interntrack`
