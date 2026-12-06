"""
Riverview Fire Department - Employee Timesheet Backend API
----------------------------------------------------------
Lightweight Flask application with SQLite / PostgreSQL (Northflank) storage,
CORS configured for riverviewfire.org, Department ID (900-999) + PIN authentication,
retro shift logging with automatic duration calculation, weekly pay period
(Monday 00:00 - Sunday 24:00) aggregation, audit logging, and CFO CSV exports.
"""

import csv
import io
from collections import defaultdict
import os
import re
from datetime import datetime, date, time as dt_time, timedelta, timezone
from functools import wraps

from flask import Flask, request, jsonify, Response, g
from flask_cors import CORS
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired
from sqlalchemy import (
    create_engine,
    Column,
    Integer,
    String,
    Float,
    Boolean,
    Text,
    DateTime,
    ForeignKey,
    or_,
    text,
)
from sqlalchemy.orm import declarative_base, sessionmaker, scoped_session, relationship
from werkzeug.security import generate_password_hash, check_password_hash

# ==============================================================================
# App & Configuration
# ==============================================================================

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get(
    "SECRET_KEY", "rvfd-timesheet-dev-secret-change-in-production"
)
TOKEN_MAX_AGE_SECONDS = int(os.environ.get("TOKEN_MAX_AGE_SECONDS", 60 * 60 * 12))  # 12h

# Database configuration: defaults to local SQLite, automatically uses PostgreSQL
# when DATABASE_URL or POSTGRES_URI is provided (e.g., on Northflank).
raw_db_url = (
    os.environ.get("DATABASE_URL", "").strip()
    or os.environ.get("POSTGRES_URI", "").strip()
)
if raw_db_url:
    if raw_db_url.startswith("postgres://"):
        raw_db_url = raw_db_url.replace("postgres://", "postgresql://", 1)
    DATABASE_URI = raw_db_url
else:
    default_db_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "timesheet.db")
    db_path = os.environ.get("SQLITE_DB_PATH", default_db_path).strip() or default_db_path
    DATABASE_URI = f"sqlite:///{db_path}"

# Configure CORS for riverviewfire.org and local development
allowed_origins_env = os.environ.get("CORS_ORIGINS", "") or os.environ.get("ALLOWED_ORIGINS", "")
if allowed_origins_env:
    allowed_origins = [o.strip() for o in allowed_origins_env.split(",") if o.strip()]
else:
    allowed_origins = [
        "https://riverviewfire.org",
        "https://www.riverviewfire.org",
        re.compile(r"^http://localhost(:\d+)?$"),
        re.compile(r"^http://127\.0\.0\.1(:\d+)?$"),
        "null",  # Allows local file:// testing
    ]

CORS(
    app,
    resources={r"/api/*": {"origins": allowed_origins}},
    expose_headers=["Content-Disposition"],
)

serializer = URLSafeTimedSerializer(app.config["SECRET_KEY"])

# ==============================================================================
# Database Setup & Models
# ==============================================================================

connect_args = {"check_same_thread": False} if DATABASE_URI.startswith("sqlite") else {}
engine = create_engine(DATABASE_URI, connect_args=connect_args, pool_pre_ping=True)
SessionLocal = scoped_session(sessionmaker(bind=engine, autoflush=False, autocommit=False))
Base = declarative_base()


def utc_now():
    return datetime.now(timezone.utc)


class Employee(Base):
    __tablename__ = "employees"

    dept_id = Column(String(3), primary_key=True)  # "900" through "999"
    name = Column(String(120), nullable=False)
    role = Column(String(20), nullable=False, default="member")  # member | officer | cfo
    ot_threshold = Column(Integer, nullable=False, default=40)   # 53 for Full-Time 24/48, 40 for standard staff
    payroll_id = Column(String(20), nullable=True, index=True)   # Paychex Worker ID
    pin_hash = Column(String(256), nullable=False)
    active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime(timezone=True), default=utc_now)

    entries = relationship("TimeEntry", back_populates="employee", cascade="all, delete-orphan")

    def to_dict(self):
        return {
            "dept_id": self.dept_id,
            "name": self.name,
            "role": self.role,
            "ot_threshold": self.ot_threshold if self.ot_threshold in (40, 53) else 40,
            "active": self.active,
            "is_reviewer": self.role in ("officer", "cfo"),
            "payroll_id": self.payroll_id or "",
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class TimeEntry(Base):
    __tablename__ = "time_entries"

    id = Column(Integer, primary_key=True, autoincrement=True)
    dept_id = Column(String(3), ForeignKey("employees.dept_id"), nullable=False, index=True)
    shift_date = Column(String(10), nullable=False, index=True)  # YYYY-MM-DD
    start_time = Column(String(5), nullable=False)               # HH:MM (00:00 - 23:59)
    end_time = Column(String(5), nullable=False)                 # HH:MM (00:00 - 24:00)
    is_overnight = Column(Boolean, nullable=False, default=False)
    duration_hours = Column(Float, nullable=False)
    pay_period_start = Column(String(10), nullable=False, index=True)  # Monday YYYY-MM-DD
    pay_period_end = Column(String(10), nullable=False, index=True)    # Sunday YYYY-MM-DD
    notes = Column(Text, nullable=True, default="")
    status = Column(String(20), nullable=False, default="pending", index=True)  # pending | approved | rejected
    reviewed_by = Column(String(120), nullable=True)
    reviewed_at = Column(DateTime(timezone=True), nullable=True)
    review_note = Column(Text, nullable=True, default="")
    created_at = Column(DateTime(timezone=True), default=utc_now)
    updated_at = Column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)

    employee = relationship("Employee", back_populates="entries")

    def to_dict(self):
        holiday_hours, holiday_name = holiday_hours_for_shift(self.shift_date, self.start_time, self.end_time)
        return {
            "id": self.id,
            "dept_id": self.dept_id,
            "employee_name": self.employee.name if self.employee else f"ID {self.dept_id}",
            "shift_date": self.shift_date,
            "start_time": self.start_time,
            "end_time": self.end_time,
            "is_overnight": self.is_overnight,
            "duration_hours": round(self.duration_hours, 2),
            "holiday_hours": min(holiday_hours, round(self.duration_hours, 2)),
            "holiday_name": holiday_name,
            "pay_period_start": self.pay_period_start,
            "pay_period_end": self.pay_period_end,
            "notes": self.notes or "",
            "status": self.status,
            "reviewed_by": self.reviewed_by,
            "reviewed_at": self.reviewed_at.isoformat() if self.reviewed_at else None,
            "review_note": self.review_note or "",
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    timestamp = Column(DateTime(timezone=True), default=utc_now, index=True)
    actor_id = Column(String(64), nullable=False)
    actor_name = Column(String(120), nullable=False)
    action = Column(String(60), nullable=False)
    target_type = Column(String(40), nullable=False)
    target_id = Column(String(64), nullable=False)
    details = Column(Text, nullable=True)

    def to_dict(self):
        return {
            "id": self.id,
            "timestamp": self.timestamp.isoformat() if self.timestamp else None,
            "actor_id": self.actor_id,
            "actor_name": self.actor_name,
            "action": self.action,
            "target_type": self.target_type,
            "target_id": self.target_id,
            "details": self.details or "",
        }


class AppSetting(Base):
    """Small key/value settings store (e.g. the Paychex company ID)."""
    __tablename__ = "app_settings"

    key = Column(String(60), primary_key=True)
    value = Column(Text, nullable=False, default="")
    updated_at = Column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class SantaPing(Base):
    """One GPS fix from the Santa tracker phone on Christmas Eve (see santa.html)."""
    __tablename__ = "santa_pings"

    id = Column(Integer, primary_key=True, autoincrement=True)
    lat = Column(Float, nullable=False)
    lng = Column(Float, nullable=False)
    accuracy_m = Column(Float, nullable=True)
    heading = Column(Float, nullable=True)
    speed_mps = Column(Float, nullable=True)
    dept_id = Column(String(3), nullable=False)
    recorded_at = Column(DateTime(timezone=True), default=utc_now, index=True)


def get_app_setting(session, key: str, default: str = "") -> str:
    row = session.get(AppSetting, key)
    return row.value if row else default


def set_app_setting(session, key: str, value: str) -> None:
    row = session.get(AppSetting, key)
    if row:
        row.value = value
    else:
        session.add(AppSetting(key=key, value=value))


@app.teardown_appcontext
def shutdown_session(exception=None):
    SessionLocal.remove()


# ==============================================================================
# Helper Functions: Validation, Time Math & Pay Periods
# ==============================================================================

DEPT_ID_REGEX = re.compile(r"^9\d{2}$")  # Matches 900 - 999
PAYROLL_ID_REGEX = re.compile(r"^[A-Za-z0-9]{1,10}$")  # Paychex Worker ID: alphanumeric, max 10
TIME_REGEX = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$|^24:00$")


def is_valid_dept_id(dept_id: str) -> bool:
    return bool(dept_id and DEPT_ID_REGEX.match(str(dept_id).strip()))


def parse_shift_date(date_str: str) -> date:
    return datetime.strptime(date_str.strip(), "%Y-%m-%d").date()


def get_weekly_pay_period(d: date) -> tuple[str, str]:
    """
    Weekly pay period runs Monday 00:00 through Sunday 24:00
    (ends at midnight between Sunday and Monday).
    """
    monday = d - timedelta(days=d.weekday())  # weekday(): Monday is 0, Sunday is 6
    sunday = monday + timedelta(days=6)
    return monday.isoformat(), sunday.isoformat()


def time_to_minutes(t_str: str) -> int:
    t_str = t_str.strip()
    if not TIME_REGEX.match(t_str):
        raise ValueError(f"Invalid time format '{t_str}'. Use HH:MM (24-hour).")
    if t_str == "24:00":
        return 24 * 60
    hh, mm = map(int, t_str.split(":"))
    if mm % 15 != 0:
        raise ValueError("Start and end times must be in 15-minute intervals (:00, :15, :30, :45).")
    return hh * 60 + mm


def format_time_12h(t_str: str) -> str:
    """
    Formats a stored "HH:MM" (24-hour) value as "h:MM AM/PM" for display in
    messages, audit logs and reports. "24:00" (end-of-day midnight) -> "12:00 AM".
    Stored values remain 24-hour "HH:MM".
    """
    try:
        hh_str, mm_str = str(t_str).strip().split(":")
        hh = int(hh_str) % 24
    except (ValueError, AttributeError):
        return str(t_str)
    suffix = "AM" if hh < 12 else "PM"
    h12 = 12 if hh % 12 == 0 else hh % 12
    return f"{h12}:{mm_str} {suffix}"


def format_time_range_12h(start: str, end: str, sep: str = "–") -> str:
    return f"{format_time_12h(start)}{sep}{format_time_12h(end)}"


def calculate_duration(start_time: str, end_time: str) -> tuple[float, bool]:
    """
    Calculates duration in hours between start_time and end_time.
    If end_time <= start_time (and end_time != 24:00), treats it as an overnight
    shift ending the following day.
    Returns (duration_hours, is_overnight).
    """
    start_mins = time_to_minutes(start_time)
    end_mins = time_to_minutes(end_time)

    if start_mins == 24 * 60:
        raise ValueError("Start time cannot be 24:00. Use 00:00 for midnight start.")

    is_overnight = False
    if end_mins <= start_mins:
        # Crosses midnight into the next day
        is_overnight = True
        diff_mins = (24 * 60 - start_mins) + end_mins
    else:
        diff_mins = end_mins - start_mins

    if diff_mins <= 0 or diff_mins > 24 * 60:
        raise ValueError("Shift duration must be between 1 minute and 24 hours.")

    duration_hours = round(diff_mins / 60.0, 2)
    return duration_hours, is_overnight


# ------------------------------------------------------------------------------
# Paid holidays: hours worked on these calendar days are paid at 1.5x.
# Holidays are the actual date (no Friday/Monday "observed" shift), midnight to midnight.
# ------------------------------------------------------------------------------
HOLIDAY_PAY_MULTIPLIER = 1.5


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """n-th weekday (Mon=0) of a month; n=-1 means the last one."""
    if n > 0:
        first = date(year, month, 1)
        return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))
    last = (date(year, month + 1, 1) if month < 12 else date(year + 1, 1, 1)) - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def get_paid_holidays(year: int) -> dict:
    """{date: holiday name} for one calendar year."""
    return {
        date(year, 1, 1): "New Year's Day",
        _nth_weekday(year, 5, 0, -1): "Memorial Day",
        date(year, 7, 4): "Independence Day",
        _nth_weekday(year, 9, 0, 1): "Labor Day",
        _nth_weekday(year, 11, 3, 4): "Thanksgiving",
        date(year, 12, 25): "Christmas Day",
    }


def holiday_hours_for_shift(shift_date_str: str, start_time: str, end_time: str) -> tuple[float, str]:
    """
    Hours of a shift that fall on a paid holiday, and the holiday name(s).
    Overnight shifts are split at midnight, so only the part on the holiday counts
    (e.g. 7 PM Dec 24 - 7 AM Dec 25 has 7 holiday hours).
    """
    try:
        day1 = parse_shift_date(shift_date_str)
        start_mins = time_to_minutes(start_time)
        end_mins = time_to_minutes(end_time)
    except (ValueError, AttributeError):
        return 0.0, ""
    if end_mins <= start_mins:
        end_mins += 24 * 60  # ends the next day
    holiday_mins, names = 0, []
    for offset in (0, 1):
        day = day1 + timedelta(days=offset)
        overlap = min(end_mins, (offset + 1) * 1440) - max(start_mins, offset * 1440)
        name = get_paid_holidays(day.year).get(day)
        if overlap > 0 and name:
            holiday_mins += overlap
            names.append(name)
    return round(holiday_mins / 60.0, 2), " / ".join(names)


def get_shift_interval_minutes(shift_date_str: str, start_time_str: str, end_time_str: str) -> tuple[int, int]:
    """
    Returns (start_abs_minutes, end_abs_minutes) from ordinal day 0 so same-day
    and overnight shifts can be compared accurately for overlaps or duplicates.
    """
    dt = parse_shift_date(shift_date_str)
    base_mins = dt.toordinal() * 1440
    s_mins = time_to_minutes(start_time_str)
    e_mins = time_to_minutes(end_time_str)
    start_abs = base_mins + s_mins
    end_abs = (base_mins + 1440 + e_mins) if e_mins <= s_mins else (base_mins + e_mins)
    return start_abs, end_abs


SPLIT_PART1_TAG = "[Part 1/2 - Split at Sun Midnight]"
SPLIT_PART2_TAG = "[Part 2/2 - Split at Sun Midnight]"


def strip_split_tags(notes: str) -> str:
    """Removes the Sunday midnight split tags from notes (the server adds them back as needed)."""
    cleaned = (notes or "").replace(SPLIT_PART1_TAG, "").replace(SPLIT_PART2_TAG, "")
    return re.sub(r"\s{2,}", " ", cleaned).strip()


def find_split_partner_entry(session, entry: TimeEntry) -> TimeEntry | None:
    """
    If `entry` is one half of an overnight Sunday midnight split shift, finds
    the matching partner entry on the adjacent day for the same employee.
    """
    notes = entry.notes or ""
    try:
        dt = parse_shift_date(entry.shift_date)
    except ValueError:
        return None

    if SPLIT_PART1_TAG in notes and entry.end_time == "24:00":
        mon_iso = (dt + timedelta(days=1)).isoformat()
        candidates = session.query(TimeEntry).filter(
            TimeEntry.dept_id == entry.dept_id,
            TimeEntry.shift_date == mon_iso,
            TimeEntry.start_time == "00:00",
        ).all()
        for c in candidates:
            if SPLIT_PART2_TAG in (c.notes or ""):
                return c
    elif SPLIT_PART2_TAG in notes and entry.start_time == "00:00":
        sun_iso = (dt - timedelta(days=1)).isoformat()
        candidates = session.query(TimeEntry).filter(
            TimeEntry.dept_id == entry.dept_id,
            TimeEntry.shift_date == sun_iso,
            TimeEntry.end_time == "24:00",
        ).all()
        for c in candidates:
            if SPLIT_PART1_TAG in (c.notes or ""):
                return c
    return None


def cleanup_orphaned_split_entries(session, dept_id: str | None = None):
    """
    Removes any pending half of a Sunday midnight split shift whose partner half
    was previously deleted by the user.
    """
    query = session.query(TimeEntry).filter(TimeEntry.status == "pending")
    if dept_id:
        query = query.filter(TimeEntry.dept_id == dept_id)

    removed_any = False
    for entry in query.all():
        notes = entry.notes or ""
        if SPLIT_PART1_TAG in notes or SPLIT_PART2_TAG in notes:
            partner = find_split_partner_entry(session, entry)
            if partner is None:
                session.delete(entry)
                removed_any = True
    if removed_any:
        session.commit()


def check_overlapping_entries(
    session,
    dept_id: str,
    shift_date_str: str,
    start_time_str: str,
    end_time_str: str,
    exclude_entry_id: int | None = None,
    also_exclude_ids: tuple = (),
) -> str | None:
    """
    Checks if the candidate shift duplicates or overlaps any existing non-rejected
    shift for the same employee. Returns a formatted error message if a conflict
    exists, or None if valid.
    """
    cleanup_orphaned_split_entries(session, dept_id)
    cand_start, cand_end = get_shift_interval_minutes(shift_date_str, start_time_str, end_time_str)
    query = session.query(TimeEntry).filter(
        TimeEntry.dept_id == dept_id,
        TimeEntry.status != "rejected",
    )
    if exclude_entry_id is not None:
        query = query.filter(TimeEntry.id != exclude_entry_id)
    if also_exclude_ids:
        query = query.filter(TimeEntry.id.notin_(list(also_exclude_ids)))

    conflicts = []
    has_exact_duplicate = False
    for existing in query.all():
        try:
            ex_start, ex_end = get_shift_interval_minutes(existing.shift_date, existing.start_time, existing.end_time)
        except ValueError:
            continue
        if cand_start < ex_end and ex_start < cand_end:
            if ex_start == cand_start and ex_end == cand_end:
                has_exact_duplicate = True
            overnight_tag = " (overnight +1d)" if existing.is_overnight else ""
            conflicts.append(
                f"{existing.shift_date} from {format_time_12h(existing.start_time)} to {format_time_12h(existing.end_time)}{overnight_tag} "
                f"({existing.duration_hours:.2f} hrs, {existing.status}, Pay Period {existing.pay_period_start})"
            )

    if not conflicts:
        return None

    joined = "; ".join(conflicts)
    if has_exact_duplicate and len(conflicts) == 1:
        return f"Duplicate time entry already submitted: {joined}."
    return (
        f"Overlapping time entry already submitted: Your shift on {shift_date_str} "
        f"({format_time_range_12h(start_time_str, end_time_str)}) overlaps with {joined}."
    )


def log_audit(session, actor_id: str, actor_name: str, action: str, target_type: str, target_id: str, details: str = ""):
    entry = AuditLog(
        actor_id=str(actor_id),
        actor_name=actor_name,
        action=action,
        target_type=target_type,
        target_id=str(target_id),
        details=details,
    )
    session.add(entry)


# ==============================================================================
# Database Initialization & Roster CSV Loader
# ==============================================================================

def parse_roster_csv_text(csv_text: str) -> tuple[list[dict], list[str]]:
    """
    Parses a roster CSV (such as Name_and_ID.csv with columns:
    AGENCY PERSONNEL ID, LAST NAME, FIRST NAME, RANK, EMPLOYMENT STATUS).
    Returns (valid_records, skipped_descriptions).
    """
    records = []
    skipped = []
    reader = csv.DictReader(io.StringIO(csv_text.lstrip("\ufeff").strip()))
    for raw_row in reader:
        row = {(k or "").strip().upper(): (v or "").strip() for k, v in raw_row.items()}
        dept_id = (
            row.get("AGENCY PERSONNEL ID")
            or row.get("DEPT_ID")
            or row.get("DEPARTMENT ID")
            or row.get("ID")
            or ""
        ).strip()

        first_name = row.get("FIRST NAME", "")
        last_name = row.get("LAST NAME", "")
        full_name = row.get("NAME") or f"{first_name} {last_name}".strip()

        if not is_valid_dept_id(dept_id):
            label = full_name or "Unknown"
            skipped.append(f"{label} (missing/invalid ID '{dept_id}')")
            continue

        if not full_name:
            skipped.append(f"ID {dept_id} (missing name)")
            continue

        rank = row.get("RANK", "")
        emp_status = row.get("EMPLOYMENT STATUS", "")
        explicit_role = row.get("ROLE", "").lower()

        rank_lower = rank.lower()
        if explicit_role in ("member", "officer", "cfo"):
            role = explicit_role
        elif dept_id == "953" or any(k in rank_lower for k in ("chief", "captain", "lieutenant", "officer")):
            role = "officer"
        elif any(k in rank_lower for k in ("administrator", "support", "cfo", "finance")):
            role = "cfo"
        else:
            role = "member"

        status_lower = emp_status.lower()
        explicit_ot = row.get("OT_THRESHOLD", "")
        if explicit_ot in ("40", "53"):
            ot_threshold = int(explicit_ot)
        elif "full time" in status_lower or "full-time" in status_lower:
            ot_threshold = 53
        else:
            ot_threshold = 40

        payroll_raw = (row.get("PAYROLL ID") or row.get("PAYCHEX ID") or row.get("WORKER ID") or "").strip()
        records.append({
            "payroll_id": payroll_raw if PAYROLL_ID_REGEX.match(payroll_raw) else None,
            "dept_id": dept_id,
            "name": full_name,
            "role": role,
            "ot_threshold": ot_threshold,
            "rank": rank,
            "employment_status": emp_status,
            "pin": row.get("PIN", "").strip(),
        })

    return records, skipped


def upsert_roster_records(session, records: list[dict], default_pin: str = "1234", admin_pin: str | None = None) -> tuple[int, int]:
    """
    Inserts or updates Employee rows from parsed roster records.
    Returns (created_count, updated_count).
    """
    env_admin_pin = os.environ.get("INITIAL_ADMIN_PIN", "").strip()
    effective_admin_pin = env_admin_pin or admin_pin or default_pin
    member_hash = generate_password_hash(default_pin)
    officer_hash = generate_password_hash(effective_admin_pin)
    created = 0
    updated = 0

    for rec in records:
        dept_id = rec["dept_id"]
        is_primary_admin = dept_id == "953"
        role = "officer" if is_primary_admin else rec["role"]
        csv_pin = (rec.get("pin") or "").strip()
        existing = session.query(Employee).filter_by(dept_id=dept_id).first()
        if existing:
            existing.name = rec["name"]
            existing.role = role
            existing.ot_threshold = rec["ot_threshold"]
            if rec.get("payroll_id"):
                existing.payroll_id = rec["payroll_id"]
            if is_primary_admin and env_admin_pin:
                existing.pin_hash = officer_hash
            elif len(csv_pin) >= 4:
                existing.pin_hash = generate_password_hash(csv_pin)
            existing.active = True
            updated += 1
        else:
            if is_primary_admin and env_admin_pin:
                pin_hash = officer_hash
            elif len(csv_pin) >= 4:
                pin_hash = generate_password_hash(csv_pin)
            else:
                pin_hash = officer_hash if role in ("officer", "cfo") else member_hash
            session.add(
                Employee(
                    dept_id=dept_id,
                    name=rec["name"],
                    role=role,
                    ot_threshold=rec["ot_threshold"],
                    payroll_id=rec.get("payroll_id"),
                    pin_hash=pin_hash,
                    active=True,
                )
            )
            created += 1

    return created, updated


def load_startup_roster_csv() -> str | None:
    """
    Checks for roster CSV content from ROSTER_CSV env var or local Name_and_ID.csv file.
    """
    env_csv = os.environ.get("ROSTER_CSV", "").strip()
    if env_csv:
        return env_csv

    custom_path = os.environ.get("ROSTER_CSV_PATH", "").strip()
    candidate_paths = [
        custom_path,
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "Name_and_ID.csv"),
    ]
    for path in candidate_paths:
        if path and os.path.isfile(path):
            with open(path, "r", encoding="utf-8-sig") as f:
                return f.read()
    return None


def init_db():
    Base.metadata.create_all(bind=engine)
    # Safe column migrations for tables created by older versions. Each runs on its
    # own connection so a failure ("column already exists") can't abort the next one
    # (PostgreSQL aborts the whole transaction after any error).
    for ddl in (
        "ALTER TABLE employees ADD COLUMN ot_threshold INTEGER NOT NULL DEFAULT 40",
        "ALTER TABLE employees ADD COLUMN payroll_id VARCHAR(20)",
    ):
        with engine.connect() as conn:
            try:
                conn.execute(text(ddl))
                conn.commit()
            except Exception:
                conn.rollback()

    session = SessionLocal()
    try:
        default_admin_pin = os.environ.get("INITIAL_ADMIN_PIN", "1234").strip() or "1234"
        default_member_pin = os.environ.get("INITIAL_MEMBER_PIN", "1234").strip() or "1234"
        admin_hash = generate_password_hash(default_admin_pin)

        # Clean up legacy demo accounts (900-910 from initial prototype or 930 bootstrap) if present
        demo_names = {
            "900": "T. Couch",
            "901": "M. Reynolds",
            "902": "J. Miller",
            "903": "S. Davis",
            "904": "R. Thompson",
            "905": "K. Patel",
            "906": "B. Henderson",
            "907": "A. Morales",
            "908": "D. Brooks",
            "909": "C. Wallace",
            "910": "H. Nguyen",
            "930": "David Hord",
        }
        has_legacy_demo = session.query(Employee).filter_by(dept_id="900", name="T. Couch").first() is not None
        if has_legacy_demo:
            session.query(TimeEntry).filter(TimeEntry.dept_id.in_(list(demo_names.keys()))).delete(synchronize_session=False)
            for d_id, d_name in demo_names.items():
                session.query(Employee).filter_by(dept_id=d_id, name=d_name).delete(synchronize_session=False)
            session.commit()
        else:
            # Also remove 930 bootstrap if it has no shift entries
            emp_930 = session.query(Employee).filter_by(dept_id="930", name="David Hord").first()
            if emp_930 and session.query(TimeEntry).filter_by(dept_id="930").count() == 0:
                session.delete(emp_930)
                session.commit()

        # Always guarantee 953 (Tyler Couch) exists as an active Officer
        admin_953 = session.query(Employee).filter_by(dept_id="953").first()
        if admin_953:
            admin_953.name = "Tyler Couch"
            admin_953.role = "officer"
            has_custom_pin = (
                session.query(AuditLog)
                .filter_by(target_id="953", action="PIN_CHANGED")
                .first()
                is not None
            )
            if not has_custom_pin:
                admin_953.pin_hash = admin_hash
            admin_953.active = True
            session.commit()
        else:
            session.add(
                Employee(
                    dept_id="953",
                    name="Tyler Couch",
                    role="officer",
                    ot_threshold=40,
                    pin_hash=admin_hash,
                    active=True,
                )
            )
            log_audit(
                session,
                actor_id="SYSTEM",
                actor_name="System Initializer",
                action="INITIAL_SEED",
                target_type="employee",
                target_id="953",
                details="Created bootstrap officer account (953 Tyler Couch). Use Roster -> Import CSV to load full roster.",
            )
            session.commit()

        # If a roster CSV is present on disk or in ROSTER_CSV env var and only 953 exists, seed from it
        csv_text = load_startup_roster_csv()
        if session.query(Employee).count() <= 1 and csv_text:
            records, skipped = parse_roster_csv_text(csv_text)
            if records:
                created, updated = upsert_roster_records(
                    session,
                    records,
                    default_pin=default_member_pin,
                    admin_pin=default_admin_pin,
                )
                skip_note = f" Skipped {len(skipped)}: {', '.join(skipped)}." if skipped else ""
                log_audit(
                    session,
                    actor_id="SYSTEM",
                    actor_name="System Initializer",
                    action="INITIAL_ROSTER_SEED",
                    target_type="employee",
                    target_id=f"{created + updated} members",
                    details=f"Seeded department members from Name_and_ID.csv.{skip_note}",
                )
                session.commit()
    except Exception as exc:
        session.rollback()
        print(f"Database seed warning: {exc}")
    finally:
        session.close()


init_db()


# ==============================================================================
# Authentication Middleware
# ==============================================================================

def create_auth_token(employee: Employee) -> str:
    return serializer.dumps({"dept_id": employee.dept_id, "role": employee.role})


def require_auth(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        auth_header = request.headers.get("Authorization", "")
        token = None
        if auth_header.startswith("Bearer "):
            token = auth_header.split(" ", 1)[1].strip()
        elif request.args.get("token"):
            token = request.args.get("token").strip()

        if not token:
            return jsonify({"error": "Authentication required. Please log in."}), 401

        try:
            payload = serializer.loads(token, max_age=TOKEN_MAX_AGE_SECONDS)
        except SignatureExpired:
            return jsonify({"error": "Session expired. Please log in again."}), 401
        except BadSignature:
            return jsonify({"error": "Invalid authentication token."}), 401

        session = SessionLocal()
        emp = session.query(Employee).filter_by(dept_id=payload.get("dept_id")).first()
        if not emp or not emp.active:
            return jsonify({"error": "Account is inactive or no longer exists."}), 403

        g.current_user = emp
        g.db = session
        return f(*args, **kwargs)

    return decorated


def require_reviewer(f):
    @wraps(f)
    @require_auth
    def decorated(*args, **kwargs):
        if g.current_user.role not in ("officer", "cfo"):
            return jsonify({"error": "Officer or CFO permissions required."}), 403
        return f(*args, **kwargs)

    return decorated


# ==============================================================================
# Rate Limiting Helpers (Database-backed across Gunicorn workers)
# ==============================================================================

LOGIN_MAX_ATTEMPTS_PER_ID = int(os.environ.get("LOGIN_MAX_ATTEMPTS_PER_ID", 5))
LOGIN_MAX_ATTEMPTS_PER_IP = int(os.environ.get("LOGIN_MAX_ATTEMPTS_PER_IP", 12))
LOGIN_LOCKOUT_WINDOW_MINUTES = int(os.environ.get("LOGIN_LOCKOUT_WINDOW_MINUTES", 15))

ENTRY_MAX_PER_MINUTE = int(os.environ.get("ENTRY_MAX_PER_MINUTE", 6))
ENTRY_MAX_PER_HOUR = int(os.environ.get("ENTRY_MAX_PER_HOUR", 30))


def get_client_ip() -> str:
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        ip = forwarded.split(",")[0].strip()
    else:
        ip = (request.remote_addr or "unknown").strip()
    return ip[:64]


def is_login_rate_limited(session, dept_id: str, client_ip: str) -> str | None:
    """
    Returns an error message if the Department ID or client IP has exceeded
    the allowed failed sign-in attempts within the lockout window.
    """
    window_start = utc_now() - timedelta(minutes=LOGIN_LOCKOUT_WINDOW_MINUTES)

    # If the account logged in successfully or had its PIN updated recently, only count failures since then
    last_reset = (
        session.query(AuditLog.timestamp)
        .filter(
            AuditLog.target_id == dept_id,
            AuditLog.action.in_(["LOGIN_SUCCESS", "PIN_CHANGED", "EMPLOYEE_UPDATED", "ROSTER_CSV_IMPORTED"]),
            AuditLog.timestamp >= window_start,
        )
        .order_by(AuditLog.timestamp.desc())
        .first()
    )
    id_cutoff = last_reset[0] if last_reset else window_start

    failed_for_id = (
        session.query(AuditLog)
        .filter(
            AuditLog.action == "LOGIN_FAILED",
            AuditLog.target_id == dept_id,
            AuditLog.timestamp > id_cutoff,
        )
        .count()
    )
    if failed_for_id >= LOGIN_MAX_ATTEMPTS_PER_ID:
        return (
            f"Too many failed sign-in attempts for ID {dept_id}. "
            f"Please wait {LOGIN_LOCKOUT_WINDOW_MINUTES} minutes or contact Tyler."
        )

    failed_for_ip = (
        session.query(AuditLog)
        .filter(
            AuditLog.action == "LOGIN_FAILED",
            AuditLog.actor_id == client_ip,
            AuditLog.timestamp >= window_start,
        )
        .count()
    )
    if failed_for_ip >= LOGIN_MAX_ATTEMPTS_PER_IP:
        return (
            f"Too many failed sign-in attempts from this network. "
            f"Please wait {LOGIN_LOCKOUT_WINDOW_MINUTES} minutes or contact Tyler."
        )

    return None


def is_entry_rate_limited(session, actor_dept_id: str) -> str | None:
    """
    Returns an error message if the authenticated member is submitting shift
    entries faster than the per-minute or per-hour threshold.
    """
    now = utc_now()
    one_min_ago = now - timedelta(minutes=1)
    one_hour_ago = now - timedelta(hours=1)
    entry_actions = ["ENTRY_CREATED", "ENTRY_CREATED_SPLIT"]

    recent_minute = (
        session.query(AuditLog)
        .filter(
            AuditLog.actor_id == actor_dept_id,
            AuditLog.action.in_(entry_actions),
            AuditLog.timestamp >= one_min_ago,
        )
        .count()
    )
    if recent_minute >= ENTRY_MAX_PER_MINUTE:
        return "Rate limit reached: Too many shifts submitted in the last minute. Please wait a moment and try again."

    recent_hour = (
        session.query(AuditLog)
        .filter(
            AuditLog.actor_id == actor_dept_id,
            AuditLog.action.in_(entry_actions),
            AuditLog.timestamp >= one_hour_ago,
        )
        .count()
    )
    if recent_hour >= ENTRY_MAX_PER_HOUR:
        return f"Rate limit reached: Maximum of {ENTRY_MAX_PER_HOUR} shift submissions per hour. Please wait or contact Tyler."

    return None


# ==============================================================================
# API Routes: Health & Authentication
# ==============================================================================

@app.route("/api/health", methods=["GET"])
def health_check():
    today = date.today()
    pp_start, pp_end = get_weekly_pay_period(today)
    return jsonify({
        "status": "ok",
        "service": "Riverview FD Timesheet API",
        "current_pay_period": {
            "start": pp_start,
            "end": pp_end,
        },
    })


@app.route("/api/auth/login", methods=["POST"])
def login():
    data = request.get_json(silent=True) or {}
    dept_id = str(data.get("dept_id", "")).strip()
    pin = str(data.get("pin", "")).strip()

    if not is_valid_dept_id(dept_id):
        return jsonify({"error": "Department ID must be between 900 and 999."}), 400
    if not pin:
        return jsonify({"error": "Please enter your PIN / password."}), 400

    client_ip = get_client_ip()
    session = SessionLocal()
    rate_err = is_login_rate_limited(session, dept_id, client_ip)
    if rate_err:
        return jsonify({"error": rate_err}), 429

    emp = session.query(Employee).filter_by(dept_id=dept_id).first()
    if not emp or not check_password_hash(emp.pin_hash, pin):
        log_audit(
            session,
            actor_id=client_ip,
            actor_name="Sign-In Attempt",
            action="LOGIN_FAILED",
            target_type="employee",
            target_id=dept_id,
            details=f"Failed login attempt for ID {dept_id}.",
        )
        session.commit()
        return jsonify({"error": "Invalid Department ID or PIN."}), 401

    if not emp.active:
        return jsonify({"error": "This Department ID is currently inactive. Contact Tyler."}), 403

    log_audit(
        session,
        actor_id=emp.dept_id,
        actor_name=emp.name,
        action="LOGIN_SUCCESS",
        target_type="employee",
        target_id=emp.dept_id,
        details="Signed in.",
    )
    session.commit()

    token = create_auth_token(emp)
    return jsonify({
        "token": token,
        "user": emp.to_dict(),
    })


@app.route("/api/auth/me", methods=["GET"])
@require_auth
def get_me():
    return jsonify({"user": g.current_user.to_dict()})


@app.route("/api/auth/change-pin", methods=["POST"])
@require_auth
def change_own_pin():
    data = request.get_json(silent=True) or {}
    current_pin = str(data.get("current_pin", "")).strip()
    new_pin = str(data.get("new_pin", "")).strip()

    if not current_pin or not new_pin:
        return jsonify({"error": "Both current PIN and new PIN are required."}), 400
    if len(new_pin) < 4:
        return jsonify({"error": "New PIN/password must be at least 4 characters."}), 400

    emp = g.current_user
    client_ip = get_client_ip()
    rate_err = is_login_rate_limited(g.db, emp.dept_id, client_ip)
    if rate_err:
        return jsonify({"error": rate_err}), 429

    if not check_password_hash(emp.pin_hash, current_pin):
        log_audit(
            g.db,
            actor_id=client_ip,
            actor_name=emp.name,
            action="LOGIN_FAILED",
            target_type="employee",
            target_id=emp.dept_id,
            details="Failed current PIN verification during PIN change.",
        )
        g.db.commit()
        return jsonify({"error": "Current PIN is incorrect."}), 400

    emp.pin_hash = generate_password_hash(new_pin)
    log_audit(
        g.db,
        actor_id=emp.dept_id,
        actor_name=emp.name,
        action="PIN_CHANGED",
        target_type="employee",
        target_id=emp.dept_id,
        details="Member updated their own PIN.",
    )
    g.db.commit()
    return jsonify({"message": "PIN updated successfully."})


# ==============================================================================
# API Routes: Time Entries (Retro Logging & Officer Review)
# ==============================================================================

@app.route("/api/entries", methods=["GET"])
@require_auth
def list_entries():
    emp = g.current_user
    is_reviewer = emp.role in ("officer", "cfo")

    cleanup_orphaned_split_entries(g.db, None if is_reviewer else emp.dept_id)
    query = g.db.query(TimeEntry)

    # Regular members only see their own entries
    if not is_reviewer or request.args.get("mine") == "true":
        query = query.filter(TimeEntry.dept_id == emp.dept_id)
    else:
        filter_dept_id = request.args.get("dept_id", "").strip()
        if filter_dept_id:
            query = query.filter(TimeEntry.dept_id == filter_dept_id)

    pay_period_start = request.args.get("pay_period_start", "").strip()
    if pay_period_start:
        query = query.filter(TimeEntry.pay_period_start == pay_period_start)

    start_date = request.args.get("start_date", "").strip()
    if start_date:
        query = query.filter(TimeEntry.shift_date >= start_date)

    end_date = request.args.get("end_date", "").strip()
    if end_date:
        query = query.filter(TimeEntry.shift_date <= end_date)

    status = request.args.get("status", "").strip()
    if status and status != "all":
        query = query.filter(TimeEntry.status == status)

    entries = query.order_by(TimeEntry.shift_date.desc(), TimeEntry.start_time.desc(), TimeEntry.id.desc()).all()
    return jsonify({
        "entries": [e.to_dict() for e in entries]
    })


@app.route("/api/entries", methods=["POST"])
@require_auth
def create_entry():
    data = request.get_json(silent=True) or {}
    emp = g.current_user
    is_reviewer = emp.role in ("officer", "cfo")

    rate_err = is_entry_rate_limited(g.db, emp.dept_id)
    if rate_err:
        return jsonify({"error": rate_err}), 429

    # Officers can log on behalf of another member if dept_id is provided
    target_dept_id = str(data.get("dept_id") or emp.dept_id).strip()
    if target_dept_id != emp.dept_id and not is_reviewer:
        return jsonify({"error": "You can only submit hours for your own Department ID."}), 403

    target_emp = g.db.query(Employee).filter_by(dept_id=target_dept_id).first()
    if not target_emp:
        return jsonify({"error": f"Department ID {target_dept_id} not found."}), 404

    shift_date_str = str(data.get("shift_date", "")).strip()
    start_time_str = str(data.get("start_time", "")).strip()
    end_time_str = str(data.get("end_time", "")).strip()
    notes = str(data.get("notes", "")).strip()

    if not shift_date_str or not start_time_str or not end_time_str:
        return jsonify({"error": "Shift date, start time, and end time are required."}), 400

    try:
        shift_dt = parse_shift_date(shift_date_str)
        duration_hours, is_overnight = calculate_duration(start_time_str, end_time_str)
    except ValueError as err:
        return jsonify({"error": str(err)}), 400

    if shift_dt > date.today() + timedelta(days=1):
        return jsonify({"error": "Shift date cannot be more than 1 day in the future."}), 400

    conflict_err = check_overlapping_entries(
        g.db,
        dept_id=target_dept_id,
        shift_date_str=shift_dt.isoformat(),
        start_time_str=start_time_str,
        end_time_str=end_time_str,
        exclude_entry_id=None,
    )
    if conflict_err:
        return jsonify({"error": conflict_err}), 409

    created_entries = []

    # Pay period ends at midnight between Sunday and Monday.
    # If a shift starts on Sunday (weekday == 6) and crosses midnight into Monday,
    # always split at 24:00 / 00:00 so each part lands in its own pay period.
    if shift_dt.weekday() == 6 and is_overnight and end_time_str != "00:00":
        # Part 1: Sunday start_time -> 24:00 (belongs to Sunday's pay period)
        sun_hours, _ = calculate_duration(start_time_str, "24:00")
        sun_pp_start, sun_pp_end = get_weekly_pay_period(shift_dt)
        entry_sun = TimeEntry(
            dept_id=target_dept_id,
            shift_date=shift_dt.isoformat(),
            start_time=start_time_str,
            end_time="24:00",
            is_overnight=False,
            duration_hours=sun_hours,
            pay_period_start=sun_pp_start,
            pay_period_end=sun_pp_end,
            notes=f"{notes} [Part 1/2 - Split at Sun Midnight]".strip(),
            status="pending",
        )
        g.db.add(entry_sun)

        # Part 2: Monday 00:00 -> end_time (belongs to new Monday pay period)
        mon_dt = shift_dt + timedelta(days=1)
        mon_hours, _ = calculate_duration("00:00", end_time_str)
        mon_pp_start, mon_pp_end = get_weekly_pay_period(mon_dt)
        entry_mon = TimeEntry(
            dept_id=target_dept_id,
            shift_date=mon_dt.isoformat(),
            start_time="00:00",
            end_time=end_time_str,
            is_overnight=False,
            duration_hours=mon_hours,
            pay_period_start=mon_pp_start,
            pay_period_end=mon_pp_end,
            notes=f"{notes} [Part 2/2 - Split at Sun Midnight]".strip(),
            status="pending",
        )
        g.db.add(entry_mon)
        g.db.flush()
        created_entries = [entry_sun, entry_mon]

        log_audit(
            g.db,
            actor_id=emp.dept_id,
            actor_name=emp.name,
            action="ENTRY_CREATED_SPLIT",
            target_type="time_entry",
            target_id=f"{entry_sun.id},{entry_mon.id}",
            details=(
                f"Logged overnight Sunday shift for {target_dept_id} ({shift_date_str} {format_time_range_12h(start_time_str, end_time_str, '-')}), "
                f"split at Sunday midnight into {sun_hours}h and {mon_hours}h."
            ),
        )
    else:
        pp_start, pp_end = get_weekly_pay_period(shift_dt)
        entry = TimeEntry(
            dept_id=target_dept_id,
            shift_date=shift_dt.isoformat(),
            start_time=start_time_str,
            end_time=end_time_str,
            is_overnight=is_overnight,
            duration_hours=duration_hours,
            pay_period_start=pp_start,
            pay_period_end=pp_end,
            notes=notes,
            status="pending",
        )
        g.db.add(entry)
        g.db.flush()
        created_entries = [entry]

        log_audit(
            g.db,
            actor_id=emp.dept_id,
            actor_name=emp.name,
            action="ENTRY_CREATED",
            target_type="time_entry",
            target_id=str(entry.id),
            details=(
                f"Logged {duration_hours}h for {target_dept_id} on {shift_date_str} "
                f"({format_time_range_12h(start_time_str, end_time_str, ' - ')})."
            ),
        )

    g.db.commit()
    return jsonify({
        "message": "Hours logged successfully.",
        "entries": [e.to_dict() for e in created_entries],
    }), 201


@app.route("/api/entries/<int:entry_id>", methods=["PUT"])
@require_auth
def update_entry(entry_id: int):
    emp = g.current_user
    is_reviewer = emp.role in ("officer", "cfo")

    entry = g.db.query(TimeEntry).filter_by(id=entry_id).first()
    if not entry:
        return jsonify({"error": "Time entry not found."}), 404

    if not is_reviewer:
        if entry.dept_id != emp.dept_id:
            return jsonify({"error": "You can only edit your own entries."}), 403
        if entry.status != "pending":
            return jsonify({"error": "Only pending entries can be edited by members."}), 400

    data = request.get_json(silent=True) or {}
    shift_date_str = str(data.get("shift_date", entry.shift_date)).strip()
    start_time_str = str(data.get("start_time", entry.start_time)).strip()
    end_time_str = str(data.get("end_time", entry.end_time)).strip()
    # Split tags are managed by the server, never by what the user typed.
    notes = strip_split_tags(str(data.get("notes", entry.notes or "")))

    try:
        shift_dt = parse_shift_date(shift_date_str)
        duration_hours, is_overnight = calculate_duration(start_time_str, end_time_str)
    except ValueError as err:
        return jsonify({"error": str(err)}), 400

    if shift_dt > date.today() + timedelta(days=1):
        return jsonify({"error": "Shift date cannot be more than 1 day in the future."}), 400

    # Pay period ends at midnight between Sunday and Monday: an overnight Sunday
    # shift is always split into Sunday -> 24:00 and Monday 00:00 -> end.
    needs_split = shift_dt.weekday() == 6 and is_overnight and end_time_str != "00:00"

    # If this entry is already one half of a split shift, its partner is the
    # other half: it is reused for the split, or released as a standalone entry.
    partner = find_split_partner_entry(g.db, entry)
    was_part1 = partner is not None and SPLIT_PART1_TAG in (entry.notes or "")
    was_part2 = partner is not None and SPLIT_PART2_TAG in (entry.notes or "")

    if needs_split and partner is not None and not is_reviewer and partner.status != "pending":
        return jsonify({
            "error": "The other half of this split shift has already been reviewed. Ask an officer to change it."
        }), 400

    conflict_err = check_overlapping_entries(
        g.db,
        dept_id=entry.dept_id,
        shift_date_str=shift_dt.isoformat(),
        start_time_str=start_time_str,
        end_time_str=end_time_str,
        exclude_entry_id=entry.id,
        also_exclude_ids=(partner.id,) if (needs_split and partner is not None) else (),
    )
    if conflict_err:
        return jsonify({"error": conflict_err}), 409

    def describe(e: TimeEntry) -> str:
        return f"{e.shift_date} {format_time_range_12h(e.start_time, e.end_time, '-')} ({e.duration_hours}h)"

    def set_times(e: TimeEntry, d: date, start: str, end: str, hours: float, overnight: bool, entry_notes: str):
        e.shift_date = d.isoformat()
        e.start_time = start
        e.end_time = end
        e.is_overnight = overnight
        e.duration_hours = hours
        e.pay_period_start, e.pay_period_end = get_weekly_pay_period(d)
        e.notes = entry_notes
        e.updated_at = utc_now()

    old_summary = describe(entry)
    old_partner_summary = describe(partner) if partner is not None else ""
    target_ids = [str(entry.id)]

    if needs_split:
        sun_hours, _ = calculate_duration(start_time_str, "24:00")
        mon_dt = shift_dt + timedelta(days=1)
        mon_hours, _ = calculate_duration("00:00", end_time_str)

        # This entry becomes Part 1 (Sunday); the partner, or a new entry, becomes Part 2 (Monday).
        set_times(entry, shift_dt, start_time_str, "24:00", sun_hours, False, f"{notes} {SPLIT_PART1_TAG}".strip())
        part2 = partner
        if part2 is None:
            part2 = TimeEntry(
                dept_id=entry.dept_id,
                status=entry.status,
                reviewed_by=entry.reviewed_by,
                reviewed_at=entry.reviewed_at,
                review_note=entry.review_note,
            )
            g.db.add(part2)
        set_times(part2, mon_dt, "00:00", end_time_str, mon_hours, False, f"{notes} {SPLIT_PART2_TAG}".strip())
        g.db.flush()
        target_ids.append(str(part2.id))

        action = "ENTRY_UPDATED_SPLIT"
        details = (
            f"Updated entry {entry.id} for {entry.dept_id}: {old_summary}"
            + (f" and split partner entry {part2.id}: {old_partner_summary}" if partner is not None else "")
            + f" -> overnight Sunday shift {shift_dt.isoformat()} {format_time_range_12h(start_time_str, end_time_str, '-')}, "
            f"split at Sunday midnight into entry {entry.id} ({sun_hours}h) and entry {part2.id} ({mon_hours}h)."
        )
    else:
        # A half that keeps its place next to midnight stays paired with its partner.
        still_part1 = was_part1 and shift_dt.isoformat() == entry.shift_date and end_time_str == "24:00"
        still_part2 = was_part2 and shift_dt.isoformat() == entry.shift_date and start_time_str == "00:00"
        if still_part1:
            notes = f"{notes} {SPLIT_PART1_TAG}".strip()
        elif still_part2:
            notes = f"{notes} {SPLIT_PART2_TAG}".strip()
        elif partner is not None:
            # The pair is broken: keep the partner as an ordinary entry rather than
            # leaving it tagged, where it would be removed as an orphaned half.
            partner.notes = strip_split_tags(partner.notes or "")
            partner.updated_at = utc_now()
            target_ids.append(str(partner.id))

        set_times(entry, shift_dt, start_time_str, end_time_str, duration_hours, is_overnight, notes)
        action = "ENTRY_UPDATED"
        details = f"Updated entry {entry.id} for {entry.dept_id}: {old_summary} -> {describe(entry)}"
        if partner is not None and not (still_part1 or still_part2):
            details += f". Entry {partner.id} ({old_partner_summary}) is no longer a split half and stays as its own entry."

    log_audit(
        g.db,
        actor_id=emp.dept_id,
        actor_name=emp.name,
        action=action,
        target_type="time_entry",
        target_id=",".join(target_ids),
        details=details,
    )
    g.db.commit()
    message = "Entry updated and split at Sunday midnight." if needs_split else "Entry updated."
    return jsonify({"message": message, "entry": entry.to_dict()})


@app.route("/api/entries/<int:entry_id>", methods=["DELETE"])
@require_auth
def delete_entry(entry_id: int):
    emp = g.current_user
    is_reviewer = emp.role in ("officer", "cfo")

    entry = g.db.query(TimeEntry).filter_by(id=entry_id).first()
    if not entry:
        return jsonify({"error": "Time entry not found."}), 404

    if not is_reviewer:
        if entry.dept_id != emp.dept_id:
            return jsonify({"error": "You can only delete your own entries."}), 403
        if entry.status != "pending":
            return jsonify({"error": "Only pending entries can be deleted by members."}), 400

    partner = find_split_partner_entry(g.db, entry)
    deleted_ids = [str(entry.id)]
    details = f"Deleted entry {entry.id} for {entry.dept_id} ({entry.shift_date} {format_time_range_12h(entry.start_time, entry.end_time, '-')}, {entry.duration_hours}h)"
    g.db.delete(entry)

    if partner and (is_reviewer or partner.status == "pending"):
        deleted_ids.append(str(partner.id))
        details += f" and split partner entry {partner.id} ({partner.shift_date} {format_time_range_12h(partner.start_time, partner.end_time, '-')}, {partner.duration_hours}h)"
        g.db.delete(partner)

    log_audit(
        g.db,
        actor_id=emp.dept_id,
        actor_name=emp.name,
        action="ENTRY_DELETED",
        target_type="time_entry",
        target_id=",".join(deleted_ids),
        details=details,
    )
    g.db.commit()
    return jsonify({"message": "Time entry deleted.", "deleted_ids": [int(i) for i in deleted_ids]})


@app.route("/api/entries/<int:entry_id>/review", methods=["POST"])
@require_reviewer
def review_entry(entry_id: int):
    emp = g.current_user
    data = request.get_json(silent=True) or {}
    new_status = str(data.get("status", "")).strip().lower()
    review_note = str(data.get("review_note", "")).strip()

    if new_status not in ("approved", "rejected", "pending"):
        return jsonify({"error": "Status must be 'approved', 'rejected', or 'pending'."}), 400

    entry = g.db.query(TimeEntry).filter_by(id=entry_id).first()
    if not entry:
        return jsonify({"error": "Time entry not found."}), 404

    if new_status in ("approved", "pending"):
        conflict_err = check_overlapping_entries(
            g.db,
            dept_id=entry.dept_id,
            shift_date_str=entry.shift_date,
            start_time_str=entry.start_time,
            end_time_str=entry.end_time,
            exclude_entry_id=entry.id,
        )
        if conflict_err:
            return jsonify({"error": conflict_err}), 409

    entry.status = new_status
    entry.reviewed_by = f"{emp.dept_id} {emp.name}"
    entry.reviewed_at = utc_now()
    entry.review_note = review_note

    log_audit(
        g.db,
        actor_id=emp.dept_id,
        actor_name=emp.name,
        action=f"ENTRY_{new_status.upper()}",
        target_type="time_entry",
        target_id=str(entry.id),
        details=(
            f"Marked entry {entry.id} ({entry.dept_id}, {entry.shift_date}, {entry.duration_hours}h) "
            f"as {new_status}." + (f" Note: {review_note}" if review_note else "")
        ),
    )
    g.db.commit()
    return jsonify({"message": f"Entry {new_status}.", "entry": entry.to_dict()})


@app.route("/api/entries/bulk-approve", methods=["POST"])
@require_reviewer
def bulk_approve():
    emp = g.current_user
    data = request.get_json(silent=True) or {}
    pay_period_start = str(data.get("pay_period_start", "")).strip()
    dept_id = str(data.get("dept_id", "")).strip()

    query = g.db.query(TimeEntry).filter(TimeEntry.status == "pending")
    if pay_period_start:
        query = query.filter(TimeEntry.pay_period_start == pay_period_start)
    if dept_id:
        query = query.filter(TimeEntry.dept_id == dept_id)

    pending_entries = query.all()
    if not pending_entries:
        return jsonify({"message": "No pending entries found for the selected filter.", "approved_count": 0})

    now = utc_now()
    ids = []
    for entry in pending_entries:
        entry.status = "approved"
        entry.reviewed_by = f"{emp.dept_id} {emp.name}"
        entry.reviewed_at = now
        ids.append(str(entry.id))

    log_audit(
        g.db,
        actor_id=emp.dept_id,
        actor_name=emp.name,
        action="BULK_APPROVED",
        target_type="time_entry",
        target_id=f"{len(ids)} entries",
        details=f"Bulk approved {len(ids)} pending entries (Pay Period: {pay_period_start or 'All'}).",
    )
    g.db.commit()
    return jsonify({
        "message": f"Approved {len(ids)} pending entries.",
        "approved_count": len(ids),
    })


# ==============================================================================
# API Routes: CFO Pay Period Summary & CSV Export
# ==============================================================================

def last_name_sort_key(name: str, dept_id: str = "") -> tuple:
    """
    Sort key for 'First Middle Last [Jr.]' (or 'Last, First') names: last name A-Z,
    then first name, then department ID. Suffixes like Jr./III are ignored.
    """
    text_value = (name or "").strip()
    if "," in text_value:
        last_part, _, first_part = text_value.partition(",")
    else:
        words = text_value.split()
        while len(words) > 1 and re.sub(r"[^a-z]", "", words[-1].lower()) in NAME_SUFFIXES:
            words.pop()
        last_part, first_part = (words[-1], " ".join(words[:-1])) if words else ("", "")
    return (last_part.strip().casefold(), first_part.strip().casefold(), dept_id or "")


def build_payroll_summary(session, pay_period_start: str = "", start_date: str = "", end_date: str = ""):
    """
    Aggregates hours by employee for a given weekly pay period (Monday-Sunday)
    or custom date range.
    """
    query = session.query(TimeEntry)
    if pay_period_start:
        query = query.filter(TimeEntry.pay_period_start == pay_period_start)
        pp_dt = parse_shift_date(pay_period_start)
        period_start_str, period_end_str = get_weekly_pay_period(pp_dt)
    elif start_date and end_date:
        query = query.filter(TimeEntry.shift_date >= start_date, TimeEntry.shift_date <= end_date)
        period_start_str, period_end_str = start_date, end_date
    else:
        today = date.today()
        period_start_str, period_end_str = get_weekly_pay_period(today)
        query = query.filter(TimeEntry.pay_period_start == period_start_str)

    entries = query.order_by(TimeEntry.dept_id.asc(), TimeEntry.shift_date.asc(), TimeEntry.start_time.asc()).all()
    employees = {e.dept_id: e for e in session.query(Employee).order_by(Employee.dept_id.asc()).all()}

    by_employee = {}
    for e in entries:
        emp_obj = employees.get(e.dept_id)
        if e.dept_id not in by_employee:
            ot_thresh = emp_obj.ot_threshold if (emp_obj and emp_obj.ot_threshold in (40, 53)) else 40
            by_employee[e.dept_id] = {
                "dept_id": e.dept_id,
                "name": emp_obj.name if emp_obj else f"ID {e.dept_id}",
                "role": emp_obj.role if emp_obj else "member",
                "ot_threshold": ot_thresh,
                "regular_hours": 0.0,
                "overtime_hours": 0.0,
                "holiday_hours": 0.0,
                "approved_hours": 0.0,
                "pending_hours": 0.0,
                "rejected_hours": 0.0,
                "total_submitted_hours": 0.0,
                "shift_count": 0,
                "approved_shift_count": 0,
            }
        rec = by_employee[e.dept_id]
        rec["shift_count"] += 1
        rec["total_submitted_hours"] = round(rec["total_submitted_hours"] + e.duration_hours, 2)
        if e.status == "approved":
            rec["approved_hours"] = round(rec["approved_hours"] + e.duration_hours, 2)
            rec["approved_shift_count"] += 1
            hol_hrs, _ = holiday_hours_for_shift(e.shift_date, e.start_time, e.end_time)
            rec["holiday_hours"] = round(rec["holiday_hours"] + min(hol_hrs, e.duration_hours), 2)
        elif e.status == "pending":
            rec["pending_hours"] = round(rec["pending_hours"] + e.duration_hours, 2)
        elif e.status == "rejected":
            rec["rejected_hours"] = round(rec["rejected_hours"] + e.duration_hours, 2)

    # Every export (summary/detailed CSV, printed report, Paychex) lists employees by last name A-Z.
    summary_rows = sorted(by_employee.values(), key=lambda r: last_name_sort_key(r["name"], r["dept_id"]))
    entry_dicts = sorted(
        (e.to_dict() for e in entries),
        key=lambda d: (last_name_sort_key(d["employee_name"], d["dept_id"]), d["shift_date"], d["start_time"]),
    )
    # Approved hours split three ways: Regular (1x), Overtime (1.5x) and Holiday (1.5x).
    # Holiday hours are always paid at 1.5x and are not stacked with overtime; overtime
    # is the non-holiday hours past the threshold. Every hour past the threshold is
    # therefore still paid at 1.5x (as holiday or overtime), as the FLSA requires.
    for r in summary_rows:
        thresh = r["ot_threshold"]
        non_holiday = round(r["approved_hours"] - r["holiday_hours"], 2)
        r["regular_hours"] = round(min(non_holiday, thresh), 2)
        r["overtime_hours"] = round(max(0.0, non_holiday - thresh), 2)

    totals = {
        "employee_count": len(summary_rows),
        "total_shifts": sum(r["shift_count"] for r in summary_rows),
        "approved_shifts": sum(r["approved_shift_count"] for r in summary_rows),
        "regular_hours": round(sum(r["regular_hours"] for r in summary_rows), 2),
        "overtime_hours": round(sum(r["overtime_hours"] for r in summary_rows), 2),
        "holiday_hours": round(sum(r["holiday_hours"] for r in summary_rows), 2),
        "approved_hours": round(sum(r["approved_hours"] for r in summary_rows), 2),
        "pending_hours": round(sum(r["pending_hours"] for r in summary_rows), 2),
        "rejected_hours": round(sum(r["rejected_hours"] for r in summary_rows), 2),
        "total_submitted_hours": round(sum(r["total_submitted_hours"] for r in summary_rows), 2),
    }

    return {
        "pay_period_start": period_start_str,
        "pay_period_end": period_end_str,
        "summary": summary_rows,
        "totals": totals,
        "entries": entry_dicts,
        "holiday_multiplier": HOLIDAY_PAY_MULTIPLIER,
        "holidays": holidays_between(period_start_str, period_end_str),
    }


def holidays_between(start_str: str, end_str: str) -> list:
    """Paid holidays from start to end (YYYY-MM-DD, inclusive), oldest first."""
    found = {}
    for year in range(parse_shift_date(start_str).year, parse_shift_date(end_str).year + 1):
        found.update(get_paid_holidays(year))
    return [
        {"date": d.isoformat(), "name": n}
        for d, n in sorted(found.items())
        if start_str <= d.isoformat() <= end_str
    ]


@app.route("/api/summary", methods=["GET"])
@require_reviewer
def get_summary():
    pay_period_start = request.args.get("pay_period_start", "").strip()
    start_date = request.args.get("start_date", "").strip()
    end_date = request.args.get("end_date", "").strip()
    try:
        data = build_payroll_summary(g.db, pay_period_start, start_date, end_date)
    except ValueError as err:
        return jsonify({"error": str(err)}), 400
    return jsonify(data)


@app.route("/api/export/csv", methods=["GET"])
@require_reviewer
def export_csv():
    export_type = request.args.get("type", "summary").strip().lower()
    pay_period_start = request.args.get("pay_period_start", "").strip()
    start_date = request.args.get("start_date", "").strip()
    end_date = request.args.get("end_date", "").strip()
    approved_only = request.args.get("approved_only", "false").lower() == "true"

    try:
        data = build_payroll_summary(g.db, pay_period_start, start_date, end_date)
    except ValueError as err:
        return jsonify({"error": str(err)}), 400

    p_start = data["pay_period_start"]
    p_end = data["pay_period_end"]

    output = io.StringIO()
    writer = csv.writer(output)

    if export_type == "detailed":
        writer.writerow([
            "Pay Period Start (Mon)",
            "Pay Period End (Sun)",
            "Department ID",
            "Employee Name",
            "Shift Date",
            "Start Time",
            "End Time",
            "Overnight",
            "Duration (Hours)",
            "Holiday Hours (1.5x)",
            "Holiday",
            "Status",
            "Reviewed By",
            "Reviewed At (UTC)",
            "Notes",
            "Review Note",
        ])
        for e in data["entries"]:
            if approved_only and e["status"] != "approved":
                continue
            writer.writerow([
                e["pay_period_start"],
                e["pay_period_end"],
                e["dept_id"],
                e["employee_name"],
                e["shift_date"],
                format_time_12h(e["start_time"]),
                format_time_12h(e["end_time"]),
                "Yes" if e["is_overnight"] else "No",
                f"{e['duration_hours']:.2f}",
                f"{e['holiday_hours']:.2f}",
                e["holiday_name"],
                e["status"].upper(),
                e["reviewed_by"] or "",
                e["reviewed_at"] or "",
                e["notes"] or "",
                e["review_note"] or "",
            ])
        filename = f"RVFD_Timesheet_Detailed_{p_start}_to_{p_end}.csv"
    else:
        # CFO Payroll Summary CSV
        writer.writerow([
            "Pay Period Start (Mon)",
            "Pay Period End (Sun)",
            "Department ID",
            "Employee Name",
            "Role",
            "OT Threshold (Hrs)",
            "Regular Approved Hours",
            "Overtime Approved Hours",
            "Holiday Approved Hours (1.5x)",
            "Total Approved Hours (Payroll)",
            "Pending Hours",
            "Rejected Hours",
            "Total Submitted Hours",
            "Approved Shifts",
            "Total Shifts",
        ])
        for row in data["summary"]:
            if approved_only and row["approved_hours"] <= 0:
                continue
            writer.writerow([
                p_start,
                p_end,
                row["dept_id"],
                row["name"],
                row["role"].upper(),
                row["ot_threshold"],
                f"{row['regular_hours']:.2f}",
                f"{row['overtime_hours']:.2f}",
                f"{row['holiday_hours']:.2f}",
                f"{row['approved_hours']:.2f}",
                f"{row['pending_hours']:.2f}",
                f"{row['rejected_hours']:.2f}",
                f"{row['total_submitted_hours']:.2f}",
                row["approved_shift_count"],
                row["shift_count"],
            ])
        # Totals footer row for CFO convenience
        t = data["totals"]
        writer.writerow([])
        writer.writerow([
            p_start,
            p_end,
            "TOTAL",
            f"{t['employee_count']} Employees",
            "",
            "",
            f"{t['regular_hours']:.2f}",
            f"{t['overtime_hours']:.2f}",
            f"{t['holiday_hours']:.2f}",
            f"{t['approved_hours']:.2f}",
            f"{t['pending_hours']:.2f}",
            f"{t['rejected_hours']:.2f}",
            f"{t['total_submitted_hours']:.2f}",
            t["approved_shifts"],
            t["total_shifts"],
        ])
        filename = f"RVFD_CFO_Payroll_Summary_{p_start}_to_{p_end}.csv"

    csv_content = output.getvalue()
    output.close()

    return Response(
        csv_content,
        mimetype="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ==============================================================================
# API Routes: Employee Roster Management (900-999) & Audit Trail
# ==============================================================================

@app.route("/api/employees", methods=["GET"])
@require_reviewer
def list_employees():
    employees = g.db.query(Employee).order_by(Employee.dept_id.asc()).all()
    return jsonify({"employees": [e.to_dict() for e in employees]})


@app.route("/api/employees", methods=["POST"])
@require_reviewer
def create_employee():
    actor = g.current_user
    data = request.get_json(silent=True) or {}
    dept_id = str(data.get("dept_id", "")).strip()
    name = str(data.get("name", "")).strip()
    role = str(data.get("role", "member")).strip().lower()
    ot_threshold = 53 if int(data.get("ot_threshold", 40) or 40) == 53 else 40
    payroll_id = str(data.get("payroll_id", "") or "").strip()
    pin = str(data.get("pin", "")).strip()

    payroll_err = validate_payroll_id(g.db, payroll_id, dept_id)
    if payroll_err:
        return jsonify({"error": payroll_err}), 400

    if not is_valid_dept_id(dept_id):
        return jsonify({"error": "Department ID must be a 3-digit number between 900 and 999."}), 400
    if not name:
        return jsonify({"error": "Employee name is required."}), 400
    if role not in ("member", "officer", "cfo"):
        return jsonify({"error": "Role must be 'member', 'officer', or 'cfo'."}), 400
    if len(pin) < 4:
        return jsonify({"error": "Initial PIN/password must be at least 4 characters."}), 400

    existing = g.db.query(Employee).filter_by(dept_id=dept_id).first()
    if existing:
        return jsonify({"error": f"Department ID {dept_id} is already assigned to {existing.name}."}), 409

    new_emp = Employee(
        dept_id=dept_id,
        name=name,
        role=role,
        ot_threshold=ot_threshold,
        payroll_id=payroll_id or None,
        pin_hash=generate_password_hash(pin),
        active=True,
    )
    g.db.add(new_emp)
    log_audit(
        g.db,
        actor_id=actor.dept_id,
        actor_name=actor.name,
        action="EMPLOYEE_CREATED",
        target_type="employee",
        target_id=dept_id,
        details=f"Added {dept_id} ({name}) with role '{role}' and {ot_threshold}h OT threshold.",
    )
    g.db.commit()
    return jsonify({"message": f"Added {dept_id} ({name}).", "employee": new_emp.to_dict()}), 201


@app.route("/api/employees/<dept_id>", methods=["PUT"])
@require_reviewer
def update_employee(dept_id: str):
    actor = g.current_user
    emp = g.db.query(Employee).filter_by(dept_id=dept_id.strip()).first()
    if not emp:
        return jsonify({"error": f"Department ID {dept_id} not found."}), 404

    data = request.get_json(silent=True) or {}
    changes = []

    if "name" in data and str(data["name"]).strip():
        new_name = str(data["name"]).strip()
        if new_name != emp.name:
            changes.append(f"name '{emp.name}' -> '{new_name}'")
            emp.name = new_name

    if "role" in data and str(data["role"]).strip().lower() in ("member", "officer", "cfo"):
        new_role = str(data["role"]).strip().lower()
        if new_role != emp.role:
            changes.append(f"role '{emp.role}' -> '{new_role}'")
            emp.role = new_role

    if "ot_threshold" in data:
        new_ot = 53 if int(data["ot_threshold"] or 40) == 53 else 40
        if new_ot != emp.ot_threshold:
            changes.append(f"ot_threshold {emp.ot_threshold}h -> {new_ot}h")
            emp.ot_threshold = new_ot

    if "payroll_id" in data:
        new_payroll = str(data.get("payroll_id") or "").strip()
        payroll_err = validate_payroll_id(g.db, new_payroll, emp.dept_id)
        if payroll_err:
            return jsonify({"error": payroll_err}), 400
        if new_payroll != (emp.payroll_id or ""):
            changes.append(f"payroll ID '{emp.payroll_id or ''}' -> '{new_payroll}'")
            emp.payroll_id = new_payroll or None

    if "active" in data:
        new_active = bool(data["active"])
        if new_active != emp.active:
            changes.append(f"active {emp.active} -> {new_active}")
            emp.active = new_active

    if "pin" in data and str(data["pin"]).strip():
        new_pin = str(data["pin"]).strip()
        if len(new_pin) < 4:
            return jsonify({"error": "PIN/password must be at least 4 characters."}), 400
        emp.pin_hash = generate_password_hash(new_pin)
        changes.append("PIN reset")

    if changes:
        log_audit(
            g.db,
            actor_id=actor.dept_id,
            actor_name=actor.name,
            action="EMPLOYEE_UPDATED",
            target_type="employee",
            target_id=emp.dept_id,
            details=f"Updated {emp.dept_id} ({emp.name}): {', '.join(changes)}.",
        )
        g.db.commit()

    return jsonify({"message": f"Updated {emp.dept_id}.", "employee": emp.to_dict()})


@app.route("/api/employees/import-csv", methods=["POST"])
@require_reviewer
def import_employees_csv():
    actor = g.current_user
    data = request.get_json(silent=True) or {}
    csv_text = str(data.get("csv_text", "")).strip()
    default_pin = str(data.get("default_pin") or os.environ.get("INITIAL_MEMBER_PIN", "1234")).strip()

    if not csv_text:
        return jsonify({"error": "CSV content is required."}), 400
    if len(default_pin) < 4:
        return jsonify({"error": "Default PIN must be at least 4 characters."}), 400

    records, skipped = parse_roster_csv_text(csv_text)
    if not records:
        return jsonify({"error": "No valid 900–999 employee rows found in CSV.", "skipped": skipped}), 400

    created, updated = upsert_roster_records(g.db, records, default_pin=default_pin)
    skip_msg = f" ({len(skipped)} skipped)" if skipped else ""
    log_audit(
        g.db,
        actor_id=actor.dept_id,
        actor_name=actor.name,
        action="ROSTER_CSV_IMPORTED",
        target_type="employee",
        target_id=f"{len(records)} members",
        details=f"Imported roster CSV: {created} added, {updated} updated{skip_msg}.",
    )
    g.db.commit()

    return jsonify({
        "message": f"Imported {len(records)} members ({created} added, {updated} updated){skip_msg}.",
        "created": created,
        "updated": updated,
        "skipped": skipped,
    })


@app.route("/api/audit-logs", methods=["GET"])
@require_reviewer
def get_audit_logs():
    """
    Audit trail, newest first. Optional filters (combine freely):
      action  - exact action code (e.g. ENTRY_APPROVED)
      actor   - who did it (Department ID, SYSTEM, or an IP for failed sign-ins)
      q       - text search across details, names, action, and target
      since / until - ISO 8601 timestamps (since inclusive, until exclusive)
      limit   - 1-500 (default 100)
    """
    try:
        limit = min(max(int(request.args.get("limit", 100)), 1), 500)
    except ValueError:
        limit = 100

    query = g.db.query(AuditLog)
    action = request.args.get("action", "").strip()
    if action:
        query = query.filter(AuditLog.action == action)
    actor = request.args.get("actor", "").strip()
    if actor:
        query = query.filter(AuditLog.actor_id == actor)
    search = request.args.get("q", "").strip()[:100]
    if search:
        escaped = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        like = f"%{escaped}%"
        query = query.filter(or_(
            AuditLog.details.ilike(like, escape="\\"),
            AuditLog.actor_name.ilike(like, escape="\\"),
            AuditLog.actor_id.ilike(like, escape="\\"),
            AuditLog.target_id.ilike(like, escape="\\"),
            AuditLog.target_type.ilike(like, escape="\\"),
            AuditLog.action.ilike(like, escape="\\"),
        ))
    for param, op in (("since", "ge"), ("until", "lt")):
        raw = request.args.get(param, "").strip()
        if not raw:
            continue
        try:
            moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return jsonify({"error": f"'{param}' must be an ISO 8601 date/time."}), 400
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        moment = moment.astimezone(timezone.utc)
        query = query.filter(AuditLog.timestamp >= moment if op == "ge" else AuditLog.timestamp < moment)

    total = query.count()
    logs = query.order_by(AuditLog.timestamp.desc(), AuditLog.id.desc()).limit(limit).all()

    # Filter choices: every action code, and every person (not IP addresses) who appears in the log
    actions = [a for (a,) in g.db.query(AuditLog.action).distinct().order_by(AuditLog.action.asc()).all()]
    names = {}
    for actor_id, actor_name in g.db.query(AuditLog.actor_id, AuditLog.actor_name).distinct().all():
        if is_valid_dept_id(actor_id) or actor_id == "SYSTEM":
            names.setdefault(actor_id, actor_name)
    for emp in g.db.query(Employee).all():
        if emp.dept_id in names:
            names[emp.dept_id] = emp.name
    actors = [{"actor_id": k, "actor_name": v} for k, v in sorted(names.items())]

    return jsonify({
        "logs": [l.to_dict() for l in logs],
        "total": total,
        "limit": limit,
        "actions": actions,
        "actors": actors,
    })


# ==============================================================================
# Paychex: Worker IDs, Company ID, and Punch Detail Import export
# ==============================================================================
#
# Real payroll IDs are never stored in this (public) repository. They are loaded
# into the database from Paychex's employee listing export via the Roster tab.

PAYCHEX_COMPANY_KEY = "paychex_company_id"
NAME_SUFFIXES = {"jr", "sr", "ii", "iii", "iv", "v"}


def validate_payroll_id(session, payroll_id: str, dept_id: str) -> str | None:
    """Returns an error message if the payroll ID is malformed or already used by someone else."""
    if not payroll_id:
        return None
    if not PAYROLL_ID_REGEX.match(payroll_id):
        return "Payroll ID must be 1-10 letters or numbers (Paychex Worker ID)."
    other = session.query(Employee).filter(Employee.payroll_id == payroll_id, Employee.dept_id != dept_id).first()
    if other:
        return f"Payroll ID {payroll_id} is already assigned to {other.dept_id} ({other.name})."
    return None


def _name_tokens(text_value: str) -> list:
    cleaned = re.sub(r"[^a-z\s-]", " ", (text_value or "").lower()).replace("-", " ")
    return [t for t in cleaned.split() if t and t not in NAME_SUFFIXES]


def parse_paychex_employee_listing(csv_text: str) -> tuple:
    """
    Parses Paychex's employee listing export. Rows look like:
        12345678,COMPANY NAME,"Last, First M",72
    (company ID, company name, "Last, First Middle", worker ID). A header row is skipped.
    """
    rows, skipped = [], []
    for raw in csv.reader(io.StringIO(csv_text.lstrip("﻿"))):
        cells = [c.strip() for c in raw]
        if not any(cells):
            continue
        if len(cells) < 4:
            skipped.append(", ".join(cells))
            continue
        company_id, full_name, worker_id = cells[0], cells[2], cells[3]
        if not PAYROLL_ID_REGEX.match(worker_id) or not company_id.isalnum():
            if rows:  # a bad row after data started (a leading header row is ignored quietly)
                skipped.append(full_name or ", ".join(cells))
            continue
        last_part, _, first_part = full_name.partition(",")
        rows.append({
            "company_id": company_id,
            "worker_id": worker_id,
            "listing_name": full_name,
            "last_tokens": _name_tokens(last_part),
            "first_tokens": _name_tokens(first_part),
        })
    return rows, skipped


def _last_name_matches(emp_tokens: list, last_tokens: list) -> bool:
    if not emp_tokens or not last_tokens:
        return False
    if len(emp_tokens) > len(last_tokens) and emp_tokens[-len(last_tokens):] == last_tokens:
        return True  # "Fernando Diaz Legorreta" vs "Diaz Legorreta"
    return emp_tokens[-1] in (last_tokens[0], last_tokens[-1])  # "Fernando Diaz" vs "Diaz Legorreta"


def match_paychex_listing(employees: list, rows: list) -> list:
    """
    Matches listing rows to roster employees.
      exact     - same last name and first name
      probable  - same last name and first initial (e.g. a nickname); needs review
      ambiguous - more than one possible member
      none      - nothing reliable; the officer picks the member by hand
    A member claimed by more than one row is marked ambiguous on every row.
    """
    results = []
    for row in rows:
        first = row["first_tokens"][0] if row["first_tokens"] else ""
        exact, probable = [], []
        for e in employees:
            tokens = _name_tokens(e.name)
            if not tokens or not _last_name_matches(tokens, row["last_tokens"]):
                continue
            if tokens[0] == first:
                exact.append(e)
            elif first and tokens[0][:1] == first[:1]:
                probable.append(e)
        if len(exact) == 1:
            status, match = "exact", exact[0]
        elif not exact and len(probable) == 1:
            status, match = "probable", probable[0]
        else:
            status, match = ("ambiguous" if (exact or probable) else "none"), None
        results.append({
            "company_id": row["company_id"],
            "worker_id": row["worker_id"],
            "listing_name": row["listing_name"],
            "status": status,
            "dept_id": match.dept_id if match else "",
            "employee_name": match.name if match else "",
            "current_payroll_id": (match.payroll_id or "") if match else "",
        })

    claimed = defaultdict(list)
    for r in results:
        if r["dept_id"]:
            claimed[r["dept_id"]].append(r)
    for rs in claimed.values():
        if len(rs) > 1:
            for r in rs:
                r.update({"status": "ambiguous", "dept_id": "", "employee_name": "", "current_payroll_id": ""})
    return results


@app.route("/api/employees/payroll-ids/preview", methods=["POST"])
@require_reviewer
def preview_payroll_ids():
    data = request.get_json(silent=True) or {}
    csv_text = str(data.get("csv_text", "")).strip()
    if not csv_text:
        return jsonify({"error": "Choose the Paychex employee listing CSV first."}), 400
    rows, skipped = parse_paychex_employee_listing(csv_text)
    if not rows:
        return jsonify({"error": 'No Paychex employee rows found. Expected: Company ID, Company, "Last, First", Worker ID.'}), 400

    employees = g.db.query(Employee).order_by(Employee.dept_id.asc()).all()
    results = match_paychex_listing(employees, rows)
    matched = {r["dept_id"] for r in results if r["dept_id"]}
    return jsonify({
        "rows": results,
        "skipped": skipped,
        "company_ids": sorted({r["company_id"] for r in rows}),
        "current_company_id": get_app_setting(g.db, PAYCHEX_COMPANY_KEY),
        "unmatched_members": [e.to_dict() for e in employees if e.active and e.dept_id not in matched],
        "employees": [e.to_dict() for e in employees],
    })


@app.route("/api/employees/payroll-ids/apply", methods=["POST"])
@require_reviewer
def apply_payroll_ids():
    actor = g.current_user
    data = request.get_json(silent=True) or {}
    assignments = data.get("assignments") or []
    company_id = str(data.get("company_id", "") or "").strip()
    if not isinstance(assignments, list) or not assignments:
        return jsonify({"error": "Select at least one member to update."}), 400
    if company_id and not re.match(r"^[A-Za-z0-9]{1,12}$", company_id):
        return jsonify({"error": "Company ID must be letters or numbers."}), 400

    by_dept, by_payroll = {}, {}
    for a in assignments:
        a = a if isinstance(a, dict) else {}
        dept_id = str(a.get("dept_id", "")).strip()
        payroll_id = str(a.get("payroll_id", "")).strip()
        if not is_valid_dept_id(dept_id) or not PAYROLL_ID_REGEX.match(payroll_id):
            return jsonify({"error": f"Invalid assignment ({dept_id} -> {payroll_id})."}), 400
        if dept_id in by_dept:
            return jsonify({"error": f"{dept_id} is selected for two different Paychex IDs."}), 400
        if payroll_id in by_payroll:
            return jsonify({"error": f"Paychex ID {payroll_id} is selected for two members."}), 400
        by_dept[dept_id] = payroll_id
        by_payroll[payroll_id] = dept_id

    employees = {e.dept_id: e for e in g.db.query(Employee).all()}
    missing = [d for d in by_dept if d not in employees]
    if missing:
        return jsonify({"error": f"Department ID(s) not found: {', '.join(missing)}."}), 404
    # Someone outside this batch already holding one of these IDs would create a duplicate
    for e in employees.values():
        if e.payroll_id and e.payroll_id in by_payroll and e.dept_id not in by_dept:
            return jsonify({
                "error": f"Paychex ID {e.payroll_id} already belongs to {e.dept_id} ({e.name}). Clear it on the roster first."
            }), 409

    # Clear first so IDs swapped within the batch don't collide
    for dept_id in by_dept:
        employees[dept_id].payroll_id = None
    g.db.flush()
    changed = []
    for dept_id, payroll_id in by_dept.items():
        employees[dept_id].payroll_id = payroll_id
        changed.append(f"{dept_id} ({employees[dept_id].name}) = {payroll_id}")

    details = f"Set Paychex Worker IDs for {len(changed)} members: " + "; ".join(changed) + "."
    if company_id and company_id != get_app_setting(g.db, PAYCHEX_COMPANY_KEY):
        set_app_setting(g.db, PAYCHEX_COMPANY_KEY, company_id)
        details += f" Paychex Company ID set to {company_id}."
    log_audit(
        g.db,
        actor_id=actor.dept_id,
        actor_name=actor.name,
        action="PAYROLL_IDS_IMPORTED",
        target_type="employee",
        target_id=f"{len(changed)} members",
        details=details,
    )
    g.db.commit()
    return jsonify({"message": f"Saved Paychex IDs for {len(changed)} members.", "updated": len(changed)})


@app.route("/api/settings/payroll", methods=["GET"])
@require_reviewer
def get_payroll_settings():
    return jsonify({"paychex_company_id": get_app_setting(g.db, PAYCHEX_COMPANY_KEY)})


@app.route("/api/settings/payroll", methods=["PUT"])
@require_reviewer
def update_payroll_settings():
    actor = g.current_user
    data = request.get_json(silent=True) or {}
    company_id = str(data.get("paychex_company_id", "") or "").strip()
    if company_id and not re.match(r"^[A-Za-z0-9]{1,12}$", company_id):
        return jsonify({"error": "Company ID must be letters or numbers."}), 400
    old = get_app_setting(g.db, PAYCHEX_COMPANY_KEY)
    if company_id != old:
        set_app_setting(g.db, PAYCHEX_COMPANY_KEY, company_id)
        log_audit(
            g.db,
            actor_id=actor.dept_id,
            actor_name=actor.name,
            action="PAYROLL_SETTINGS_UPDATED",
            target_type="settings",
            target_id=PAYCHEX_COMPANY_KEY,
            details=f"Paychex Company ID '{old}' -> '{company_id}'.",
        )
        g.db.commit()
    return jsonify({"message": "Payroll settings saved.", "paychex_company_id": company_id})


def _paychex_time(hhmm: str) -> str:
    """'HH:MM' (24h, '24:00' allowed) -> Paychex standard time 'HH:MMAM' / 'HH:MMPM'."""
    h, m = map(int, hhmm.split(":"))
    return dt_time(h % 24, m).strftime("%I:%M%p")


@app.route("/api/export/paychex", methods=["GET"])
@require_reviewer
def export_paychex():
    """
    Approved shifts for one pay period as a Paychex Punch Detail Import .csv
    (the spec requires CSV, MM/DD/YYYY dates, HH:MMAM/PM times):
    Company ID | Worker ID | Punch/Apply Date | Punch Time 1 | Punch Time 2 | Total Hours
    One row per approved time entry (overnight shifts: date = start date).
    Punch detail only attaches to checks that already exist in the Paychex payroll;
    it does not create checks or pay.
    """
    pay_period_start = request.args.get("pay_period_start", "").strip()
    try:
        data = build_payroll_summary(g.db, pay_period_start)
    except ValueError as err:
        return jsonify({"error": str(err)}), 400

    company_id = get_app_setting(g.db, PAYCHEX_COMPANY_KEY)
    if not company_id:
        return jsonify({"error": "Set the Paychex Company ID first (Roster tab > Import Paychex IDs)."}), 400

    approved = [e for e in data["entries"] if e["status"] == "approved"]
    if not approved:
        return jsonify({"error": "No approved hours in this pay period to export."}), 400

    employees = {e.dept_id: e for e in g.db.query(Employee).all()}
    missing = sorted({
        f"{e['dept_id']} {e['employee_name']}" for e in approved
        if not (employees.get(e["dept_id"]) and employees[e["dept_id"]].payroll_id)
    })
    if missing:
        return jsonify({
            "error": "These members have approved hours but no Paychex ID, so their pay would be left out: "
                     + ", ".join(missing) + ". Add their Payroll ID on the Roster tab, then export again.",
            "missing": missing,
        }), 400

    # Paychex accepts -24.00 to 24.00 Total Hours per line.
    too_long = sorted({
        f"{e['dept_id']} {e['employee_name']} on {e['shift_date']} ({float(e['duration_hours']):.2f} h)"
        for e in approved if float(e["duration_hours"]) > 24
    })
    if too_long:
        return jsonify({
            "error": "Paychex allows at most 24.00 hours per punch line. Split these shifts first: "
                     + ", ".join(too_long) + ".",
        }), 400

    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(["Company ID", "Worker ID", "Punch/Apply Date", "Punch Time 1", "Punch Time 2", "Total Hours"])
    rows = approved  # already sorted by last name, then shift date/time (build_payroll_summary)
    for e in rows:
        writer.writerow([
            company_id,
            employees[e["dept_id"]].payroll_id,
            datetime.strptime(e["shift_date"], "%Y-%m-%d").strftime("%m/%d/%Y"),
            _paychex_time(e["start_time"]),
            _paychex_time(e["end_time"]),
            f"{float(e['duration_hours']):.2f}",
        ])

    actor = g.current_user
    log_audit(
        g.db,
        actor_id=actor.dept_id,
        actor_name=actor.name,
        action="PAYCHEX_EXPORTED",
        target_type="pay_period",
        target_id=data["pay_period_start"],
        details=(
            f"Exported {len(rows)} approved shifts for {data['pay_period_start']} to "
            f"{data['pay_period_end']} in Paychex Punch Detail format."
        ),
    )
    g.db.commit()
    filename = f"RVFD_Paychex_Punch_Import_{data['pay_period_start']}_to_{data['pay_period_end']}.csv"
    return Response(
        buffer.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )

# ==============================================================================
# Santa Tracker (Christmas Eve "Good Night Santa" drive)
# ==============================================================================
# A signed-in member's phone/iPad (santa_driver.html) sends its GPS position while
# tracking is on; the public map (santa.html) polls GET /api/santa. Nothing about
# the location is public while tracking is off.

SANTA_TRAIL_RESET_HOURS = 12      # Start clears fixes older than this (so last year's route is gone,
                                  # but a stop/restart on the same night keeps the trail).
SANTA_MIN_SECONDS_BETWEEN_PINGS = 2
SANTA_MAX_TRAIL_POINTS = 3000


def _utc_iso(moment: datetime | None) -> str | None:
    if moment is None:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.isoformat()


def _santa_is_active(session) -> bool:
    return get_app_setting(session, "santa_active", "") == "1"


def _santa_status(session) -> dict:
    return {
        "active": _santa_is_active(session),
        "started_at": get_app_setting(session, "santa_started_at", "") or None,
        "server_time": _utc_iso(utc_now()),
    }


def _santa_ping_dict(p: SantaPing) -> dict:
    return {
        "id": p.id,
        "lat": round(p.lat, 6),
        "lng": round(p.lng, 6),
        "accuracy_m": round(p.accuracy_m, 1) if p.accuracy_m is not None else None,
        "heading": round(p.heading) if p.heading is not None else None,
        "speed_mps": round(p.speed_mps, 1) if p.speed_mps is not None else None,
        "recorded_at": _utc_iso(p.recorded_at),
    }


def _optional_float(value, low: float, high: float) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number < low or number > high:  # NaN or out of range
        return None
    return number


@app.route("/api/santa", methods=["GET"])
def get_santa_location():
    """Public: Santa's latest position and the trail since `since` (a ping id)."""
    session = SessionLocal()
    status = _santa_status(session)
    status.update({"location": None, "trail": []})
    if status["active"]:
        try:
            since = max(0, int(request.args.get("since", 0)))
        except (TypeError, ValueError):
            since = 0
        latest = session.query(SantaPing).order_by(SantaPing.id.desc()).first()
        if latest:
            status["location"] = _santa_ping_dict(latest)
            trail = (
                session.query(SantaPing.id, SantaPing.lat, SantaPing.lng)
                .filter(SantaPing.id > since)
                .order_by(SantaPing.id.desc())
                .limit(SANTA_MAX_TRAIL_POINTS)
                .all()
            )
            status["trail"] = [[pid, round(lat, 6), round(lng, 6)] for pid, lat, lng in reversed(trail)]
    response = jsonify(status)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/api/santa/start", methods=["POST"])
@require_auth
def start_santa_tracking():
    session = g.db
    cutoff = utc_now() - timedelta(hours=SANTA_TRAIL_RESET_HOURS)
    session.query(SantaPing).filter(SantaPing.recorded_at < cutoff).delete(synchronize_session=False)
    was_active = _santa_is_active(session)
    set_app_setting(session, "santa_active", "1")
    if not was_active:
        set_app_setting(session, "santa_started_at", _utc_iso(utc_now()))
        log_audit(
            session,
            actor_id=g.current_user.dept_id,
            actor_name=g.current_user.name,
            action="SANTA_TRACKING_STARTED",
            target_type="santa",
            target_id="santa",
            details="Started sharing Santa's location on the public tracker.",
        )
    session.commit()
    return jsonify(_santa_status(session))


@app.route("/api/santa/stop", methods=["POST"])
@require_auth
def stop_santa_tracking():
    session = g.db
    if _santa_is_active(session):
        set_app_setting(session, "santa_active", "")
        log_audit(
            session,
            actor_id=g.current_user.dept_id,
            actor_name=g.current_user.name,
            action="SANTA_TRACKING_STOPPED",
            target_type="santa",
            target_id="santa",
            details="Stopped sharing Santa's location; the public tracker no longer shows it.",
        )
        session.commit()
    return jsonify(_santa_status(session))


@app.route("/api/santa/location", methods=["POST"])
@require_auth
def post_santa_location():
    session = g.db
    if not _santa_is_active(session):
        return jsonify({"error": "Tracking is off. Tap Start Tracking to share Santa's location."}), 409

    data = request.get_json(silent=True) or {}
    lat = _optional_float(data.get("lat"), -90, 90)
    lng = _optional_float(data.get("lng"), -180, 180)
    if lat is None or lng is None:
        return jsonify({"error": "A valid latitude and longitude are required."}), 400

    now = utc_now()
    last = session.query(SantaPing).order_by(SantaPing.id.desc()).first()
    if last and last.recorded_at:
        last_at = last.recorded_at if last.recorded_at.tzinfo else last.recorded_at.replace(tzinfo=timezone.utc)
        if (now - last_at).total_seconds() < SANTA_MIN_SECONDS_BETWEEN_PINGS:
            return jsonify({"stored": False, "reason": "too_soon"})

    ping = SantaPing(
        lat=lat,
        lng=lng,
        accuracy_m=_optional_float(data.get("accuracy"), 0, 100000),
        heading=_optional_float(data.get("heading"), 0, 360),
        speed_mps=_optional_float(data.get("speed"), 0, 100),
        dept_id=g.current_user.dept_id,
        recorded_at=now,
    )
    session.add(ping)
    session.commit()
    return jsonify({"stored": True, "id": ping.id, "recorded_at": _utc_iso(ping.recorded_at)})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    debug_mode = os.environ.get("FLASK_DEBUG", "false").lower() in ("true", "1")
    app.run(host="0.0.0.0", port=port, debug=debug_mode)
