# LinkedIn Connection Harvester, Enrichment & Outreach Pipeline (100% Local)

A self-contained, zero-API-key, zero-CSV-dependency Python pipeline for Windows that:
1. **Harvests** connection profile links directly from your logged-in LinkedIn Connections page (resumable across runs).
2. **Enriches** profiles deterministically using Playwright + BeautifulSoup + `python-dateutil` (no LLMs, strict daily caps, randomized human-like pauses).
3. **Matches & Emails** relevant connections using rule-based keyword scoring and plain-text templates via `DRY_RUN` Excel drafts or standard SMTP (`smtplib`).

All state is persisted continuously after **every single record** in SQLite (`output/pipeline_state.db`) and synced atomically to Excel (`output/linkedin_connections_enriched.xlsx`).

---

## Project Structure

```text
Pavan_job/
├── .env.example                 # Template configuration (copy to .env)
├── .gitignore
├── requirements.txt
├── README.md
├── browser_profile/             # Created on first run; stores your manual LinkedIn session
├── input/
│   ├── target_config.json       # Your profile, target roles, locations & email templates
│   └── resume.pdf               # (Optional) Place your resume here to attach when emailing
├── output/
│   ├── pipeline_state.db        # Local SQLite database (auto-created)
│   └── linkedin_connections_enriched.xlsx  # Master Excel workbook (Connections + Email Drafts)
├── src/
│   ├── __init__.py
│   ├── config.py                # .env loader & settings
│   ├── utils.py                 # URL normalization, date/interval math, role classification
│   ├── database.py              # SQLite persistence & atomic Excel sync
│   ├── browser_utils.py         # Persistent Playwright launcher & safety challenge detection
│   ├── harvest_connections.py   # Stage 1: Connection list harvester
│   ├── enrich_profiles.py       # Stage 2: Safe profile enrichment engine
│   └── outreach_agent.py        # Stage 3: Rule-based matcher & SMTP outreach agent
└── tests/
    ├── test_database.py
    ├── test_parsers_and_outreach.py
    └── test_utils.py
```

---

## Setup (Windows PowerShell)

### 1. Install Python 3.10+
If Python is not yet installed, download Python 3.11 or 3.12 from [python.org](https://www.python.org/downloads/windows/) (check **"Add python.exe to PATH"** during installation), or install via `winget`:

```powershell
winget install Python.Python.3.12
```

Verify in a fresh PowerShell window:

```powershell
python --version
```

### 2. Create Virtual Environment & Install Dependencies

```powershell
cd C:\Users\pavan\Downloads\Pavan_job
python -m venv .venv
.\.venv\Scripts\Activate.ps1
```

> If PowerShell blocks script execution (`PSSecurityException`), run once:
> ```powershell
> Set-ExecutionPolicy -ExecutionPolicy RemoteSigned -Scope CurrentUser
> ```

Install packages and Playwright's Chromium browser:

```powershell
pip install -r requirements.txt
playwright install chromium
```

*(Optional)* If you prefer using Microsoft Edge or Google Chrome already installed on Windows, set `BROWSER_CHANNEL=msedge` or `BROWSER_CHANNEL=chrome` in `.env`.

### 3. Configure `.env` and `input/target_config.json`

Copy `.env.example` to `.env`:

```powershell
Copy-Item .env.example .env
```

Review and customize:
- **`.env`**: Adjust caps (`MAX_HARVEST_PER_RUN=250`, `MAX_PROFILES_PER_DAY=60`), keep `DRY_RUN=True` initially, and add your SMTP credentials later when ready to send.
- **`input/target_config.json`**: Update `my_profile` (`name`, `current_role_summary`, `top_skills`, `resume_path`), `target_roles`, `preferred_locations`, and `email_templates`.
- **`input/resume.pdf`** *(optional)*: Drop your PDF or `.docx` resume into `input/` if you want it attached when `DRY_RUN=False`.

---

## Running the 3-Stage Pipeline

Activate your virtual environment before running any stage:

```powershell
.\.venv\Scripts\Activate.ps1
```

### Stage 1: Harvest Connection Links (`src/harvest_connections.py`)

```powershell
python -m src.harvest_connections
```

- **First run:** A browser window opens to `https://www.linkedin.com/mynetwork/invite-connect/connections/`. If you are not logged in, sign in manually in that browser window (including 2FA). The script automatically detects when login finishes and saves your cookies in `./browser_profile/`.
- **Resumable harvesting:** Scrolls smoothly (`2.5–5.5s` pauses), clicks `"Show more results"` if rendered, deduplicates strictly by normalized `Profile URL`, and stops automatically at `MAX_HARVEST_PER_RUN` (default `250`) or after `5` consecutive scroll stalls.
- Run Stage 1 across multiple sessions/days until all ~2,700 connections are harvested.

### Stage 2: Enrich Profiles Safely (`src/enrich_profiles.py`)

```powershell
python -m src.enrich_profiles
```

- Reads `Pending` rows from SQLite and stops automatically once `MAX_PROFILES_PER_DAY` (default `60`) is reached for the current date.
- Uses `25–65s` randomized delays between profiles plus `2–4 minute` breaks every `15–20` profiles.
- Smoothly scrolls to Experience & Skills, opens the **Contact info** overlay for Email/Phone, calculates `Current Company Tenure (Years)` and interval-merged `Total Experience (Years)`, classifies `Role Category`, and syncs every profile immediately to Excel.
- If LinkedIn shows a CAPTCHA, checkpoint, or rate-limit warning, the script pauses immediately and alerts you in the terminal.
- **Note:** Close `output/linkedin_connections_enriched.xlsx` in Excel while Stage 1 or Stage 2 is running so the workbook can update continuously without file-lock warnings (SQLite always saves regardless).

### Stage 3: Role Matching & Email Outreach (`src/outreach_agent.py`)

#### Step 3A: Generate Drafts First (`DRY_RUN=True`, default)

```powershell
python -m src.outreach_agent
```

- Evaluates all `Completed` profiles that have an `Email` and `Outreach Status == "Not Started"`.
- Computes `Match Score` (`0–100`) and `Matched Target Role` from `input/target_config.json`.
- Renders personalized subjects and plain-text bodies into the **`Email Drafts`** sheet of `output/linkedin_connections_enriched.xlsx` and sets `Outreach Status = "Drafted"`.

#### Step 3B: Review & Send via SMTP (`DRY_RUN=False`)

1. Open `output/linkedin_connections_enriched.xlsx` and inspect the **`Email Drafts`** tab.
   - You can directly edit any `Subject` or `Body` cell, or set `Draft Status` to `Skipped` (to exclude) or `Approved`.
   - Save and close Excel.
2. Update `.env`:
   - Set `DRY_RUN=False`
   - Optional: set `SEND_ONLY_APPROVED=True` if you only want to send rows manually marked `Approved` in Excel.
   - Fill in `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, and `SMTP_PASSWORD` (for Gmail, generate a 16-character **Google App Password** under Google Account Security; do not use your regular password).
3. Run:

```powershell
python -m src.outreach_agent
```

- Sends emails with `45–90s` randomized pauses, attaches `resume.pdf` if present, and updates `Outreach Status = "Sent"` after every single email.

---

## Running Unit Tests

```powershell
pytest -v
```
