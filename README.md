# 🎓 Internship Auto-Applier

Automates finding and applying to internships on **LinkedIn (Easy Apply)** and **Handshake (native applications)**. Built with Playwright + pytest.

---

## ⚙️ Setup

```bash
# 1. Install Python dependencies
pip install -r requirements.txt

# 2. Install Playwright browsers
playwright install chromium
```

---

## ✏️ Configure Before Running

Open **`conftest.py`** and fill in the `CONFIG` dict at the top:

| Field | What to set |
|---|---|
| `search_query` | e.g. `"data science internship"` or `"product management internship"` |
| `linkedin_email` / `linkedin_password` | Your LinkedIn login (or leave blank to log in manually) |
| `handshake_email` / `handshake_password` | Your Handshake login (or leave blank) |
| `resume_path` | **Absolute path** to your resume PDF, e.g. `/Users/you/resume.pdf` |
| `max_applications_per_platform` | How many jobs to attempt per site |
| `submit_applications` | **`False`** = dry run (recommended first). Set `True` to actually submit. |

Also edit the **`COVER_LETTER_TEMPLATE`** in `conftest.py` to reflect your actual background.

---

## 🚀 Running

```bash
# Run BOTH platforms
pytest test_linkedin.py test_handshake.py -v -s

# Run LinkedIn only
pytest test_linkedin.py -v -s

# Run Handshake only
pytest test_handshake.py -v -s
```

The `-s` flag is important — it shows print output so you can watch progress in real time.

---

## 🔍 How It Works

### LinkedIn
1. Logs into LinkedIn (auto or manual)
2. Searches with filters: **Easy Apply only** + **Internship job type**
3. For each job card, clicks Easy Apply and walks through the modal:
   - Fills contact info, uploads resume, fills cover letter textarea
   - Advances through multi-step forms automatically
4. On the final Review step, submits (or skips if dry run)

### Handshake
1. Logs into Handshake (auto or manual)
2. Searches filtered to **Internship** job type
3. For each result, checks whether the Apply button is **native** (not external)
4. Skips any job that redirects to an external company site
5. Fills the Handshake application form: resume, cover letter, dropdowns, GPA

---

## ⚠️ Important Notes

- **Run in dry-run mode first** (`submit_applications: False`) to verify forms fill correctly before going live
- The browser runs **visibly** (not headless) intentionally — this reduces bot detection and lets you intervene if needed
- Both platforms use bot detection. If you get blocked or see a CAPTCHA, pause and complete it manually
- `slow_mo` in config adds a delay between actions — don't set it below 500ms
- This is a best-effort automation; multi-step forms with unusual questions may stall and get skipped automatically

---

## 📁 File Structure

```
internship_applier/
├── conftest.py          ← CONFIG, cover letter template, shared fixtures
├── test_linkedin.py     ← LinkedIn Easy Apply automation
├── test_handshake.py    ← Handshake native apply automation
├── requirements.txt
└── README.md
```
