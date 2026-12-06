# Riverview Fire Department — Employee Timesheet Backend

Lightweight Flask backend for the Riverview Fire Department retro timesheet & CFO payroll portal (`timesheet.html`).

## Features
- **Department ID Authentication (`900–999` + PIN/Password)**:
  - Hashed PINs using Werkzeug security and signed session tokens via `itsdangerous`.
  - Roles: `member` (log & manage own pending shifts), `officer` (approve/reject shifts, manage roster, view audit trail), and `cfo` (payroll summaries, CSV/PDF exports, review access).
- **Retro Shift Logging with Auto-Calculated Duration**:
  - Calculates duration automatically from `Start Time` and `End Time` (supports overnight shifts crossing midnight).
  - **Weekly Pay Period Cutoff (Sunday 24:00 / Monday 00:00)**: Automatically groups shifts into `Monday 00:00 – Sunday 24:00` weekly pay periods and splits overnight Sunday shifts at midnight across the two pay periods. The split is always applied; users cannot turn it off.
- **Holiday Pay (1.5x)**:
  - Paid holidays: New Year's Day (Jan 1), Memorial Day (last Mon in May), Independence Day (Jul 4), Labor Day (first Mon in Sep), Thanksgiving (fourth Thu in Nov) and Christmas Day (Dec 25), on the actual date (no observed Friday/Monday), midnight to midnight. The list is `get_paid_holidays()` in `app.py`.
  - Hours worked on a holiday are reported as **Holiday Hours**, paid at 1.5x. Overnight shifts are split at midnight, so only the part on the holiday counts.
  - Approved hours are split into Regular (1x), Overtime (1.5x) and Holiday (1.5x). Holiday hours are not counted again as overtime: overtime is the non-holiday hours past the 40h / 53h threshold.
  - Shown on the Payroll tab, the Summary and Detailed CSVs, the printed report, and as a Holiday badge on shifts.
- **Storage**:
  - Uses **SQLite** (`timesheet.db`) automatically out of the box for local use.
  - Automatically switches to **PostgreSQL** when `DATABASE_URL` is set (e.g., on Northflank).
- **CFO Exports**:
  - One-click **CFO Payroll Summary CSV** (aggregated by employee for the selected Monday–Sunday week).
  - One-click **Detailed Shift Audit CSV** (every individual shift record with review timestamps).
  - Printable / Save-as-PDF formal **Weekly Payroll Timesheet Summary & Sign-Off Report** in `timesheet.html`.
- **Paychex**:
  - Each member has a **Payroll ID** (their Paychex Worker ID), shown and editable on the Roster tab. IDs are unique and alphanumeric (max 10). The roster CSV import also accepts an optional `PAYROLL ID` column.
  - **Import Paychex IDs** (Roster tab) reads Paychex's employee listing export (`Company ID, Company, "Last, First M", Worker ID`, no header). It matches names to the roster, lets an officer review the matches (exact, double-check, or pick by hand), then saves the IDs and the Paychex **Company ID**. Real IDs live only in the database, never in this public repository.
  - **Paychex Import** (Payroll tab) downloads the selected week's **approved** shifts as a `.csv` in Paychex's *Punch Detail Import* layout: `Company ID | Worker ID | Punch/Apply Date | Punch Time 1 | Punch Time 2 | Total Hours`, one row per shift (overnight shifts use the start date), with `MM/DD/YYYY` dates and `HH:MMAM`/`HH:MMPM` times as the spec requires. Punch detail only attaches to checks that already exist in the Paychex payroll (otherwise Paychex reports `WEBIMPORT602 Worker doesn't have a check in this pay period`), so enter or import each member's hours in Paychex first, then import this file. Paychex allows at most 24.00 hours per line. The export refuses to run if the Company ID is missing or if anyone with approved hours has no Payroll ID, so no one's pay is silently left out.

- **Santa Tracker (Christmas Eve)**:
  - `santa_driver.html` (members only, same Dept ID + PIN) shares the phone/iPad's GPS position while **Start Sharing** is on: every 10 m of movement or every 20 s while parked.
  - `santa.html` is the public map. It polls `GET /api/santa` (no sign-in) every 5 s and shows Santa's position and trail only while sharing is on; once someone taps **Stop**, the API returns no location at all.
  - Endpoints: `GET /api/santa?since=<id>` (public), `POST /api/santa/start`, `POST /api/santa/stop`, `POST /api/santa/location` (signed in). Start/stop are written to the audit log.
  - Fixes are stored in `santa_pings`. Start clears fixes older than 12 hours, so a stop/restart on the same night keeps the trail but last year's route is gone.

---

## Local Development

```powershell
cd timesheet_backend
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python app.py
```

The API will start on `http://127.0.0.1:5000`. Open `timesheet.html` in your browser.

### Initial Seed Accounts (Created on first startup)
| Dept ID | Role | Default PIN | Description |
| :--- | :--- | :--- | :--- |
| **900** | `officer` | `1234` | Fire Chief / Reviewing Officer |
| **901** | `cfo` | `1234` | Department CFO |
| **902** | `member` | `1234` | Sample Firefighter |
| **903** | `member` | `1234` | Sample Engineer |

*(Officers can add any Department ID from `900` to `999` and change PINs inside the **Roster & IDs** tab.)*

---

## Deploying to Northflank

1. Create a new **Combined Service** (or build from this repo with Build Context set to `/timesheet_backend` and `Dockerfile`).
2. Set Environment Variables:
   - `SECRET_KEY`: A strong random secret string for signing login tokens.
   - `INITIAL_ADMIN_PIN`: Initial PIN for accounts `900` and `901` on first boot.
   - `DATABASE_URL`: Link your Northflank PostgreSQL addon connection string (or mount a persistent volume for SQLite).
   - `CORS_ORIGINS` (optional): Defaults to `https://riverviewfire.org,https://www.riverviewfire.org`.
3. Once deployed, copy your Northflank service URL (e.g. `https://site--timesheet--xxxx.code.run`) into `CONFIG.PROD_BACKEND_URL` in `timesheet.html`.
