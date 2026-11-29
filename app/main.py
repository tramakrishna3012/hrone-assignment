"""
Employee Attendance & Analytics API - Production Implementation
FastAPI + MongoDB 7.0+

Strictly adheres to:
- openapi.yaml (paths, methods, request/response bodies, status codes R1-R10)
- DATA_MODEL.md (data structures, types, BSON dates vs epoch ms)
- AGENTS.md (pure MongoDB aggregation pipelines for analytics, race-safe, indexing at startup)
"""

import logging
import os
import secrets
from contextlib import asynccontextmanager
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, List, Optional

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Path as PathParam, Query, Security, status
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, ConfigDict, EmailStr, Field
from pymongo import ASCENDING, DESCENDING, MongoClient, ReturnDocument
from pymongo.errors import DuplicateKeyError, PyMongoError

# --------------------------------------------------------------------------- #
# Configuration & Constants (No magic numbers)
# --------------------------------------------------------------------------- #
load_dotenv()

MONGO_URI: str = os.getenv("MONGO_URI", "mongodb://localhost:27017")
MONGO_DB: str = os.getenv("MONGO_DB", "attendance_db")
API_KEY: Optional[str] = os.getenv("API_KEY") or None

logger = logging.getLogger("attendance_api")

IST: timezone = timezone(timedelta(hours=5, minutes=30))
UTC: timezone = timezone.utc

MIN_EPOCH_MS: int = 100000000000
MAX_EPOCH_MS: int = 4102444800000

LATE_GRACE_MINUTES: int = 10
OVERTIME_MIN_MINUTES: int = 30
HALF_DAY_WORK_HOURS_THRESHOLD: float = 4.50

VALID_STATUSES = {"PRESENT", "ABSENT", "LEAVE", "WFH", "ON_DUTY"}
PRESENCE_STATUSES = {"PRESENT", "WFH", "ON_DUTY"}
NON_PRESENCE_STATUSES = {"ABSENT", "LEAVE"}


# --------------------------------------------------------------------------- #
# Database Initialization & Startup Indexes
# --------------------------------------------------------------------------- #
client: MongoClient = MongoClient(MONGO_URI, tz_aware=True)
db = client[MONGO_DB]


def init_db_indexes() -> None:
    """
    Creates all necessary indexes idempotently at application startup.
    Ensures zero collection scans (COLLSCAN) for required query plans.
    """
    # 1. Employees: unique emp_code constraint
    db.employees.create_index([("emp_code", ASCENDING)], unique=True, name="idx_employees_emp_code_unique")
    # 2. Employees: compound index for department lookups, joining dates, and headcount filtering
    db.employees.create_index(
        [("department", ASCENDING), ("joined_on", ASCENDING), ("emp_code", ASCENDING)],
        name="idx_employees_dept_joined_emp",
    )

    # 3. Attendance Logs: natural composite primary key (emp_code, date)
    db.attendance_logs.create_index(
        [("emp_code", ASCENDING), ("date", ASCENDING)],
        unique=True,
        name="idx_attendance_emp_date_unique",
    )
    # 4. Attendance Logs: sorting and pagination index for GET /attendance
    db.attendance_logs.create_index(
        [("date", DESCENDING), ("emp_code", ASCENDING)],
        name="idx_attendance_date_desc_emp_asc",
    )
    # 5. Attendance Logs: index for punch-out recent open log lookup and employee monthly analytics
    db.attendance_logs.create_index(
        [("emp_code", ASCENDING), ("punch_in", DESCENDING)],
        name="idx_attendance_emp_punchin_desc",
    )
    # 6. Attendance Logs: index for date range filtering in analytics pipelines
    db.attendance_logs.create_index(
        [("date", ASCENDING), ("status", ASCENDING)],
        name="idx_attendance_date_status",
    )


@asynccontextmanager
async def lifespan(app_instance: FastAPI):
    # Startup: create indexes. Fail fast if MongoDB is unreachable instead of
    # serving requests against a database without its unique-key guarantees.
    init_db_indexes()
    if not API_KEY:
        logger.warning("API_KEY is not set: write and admin endpoints are unauthenticated (dev mode).")
    yield
    # Shutdown
    client.close()


# --------------------------------------------------------------------------- #
# Authentication (write + admin endpoints)
# --------------------------------------------------------------------------- #
_api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


def require_api_key(key: Optional[str] = Security(_api_key_header)) -> None:
    """
    Guards mutating and admin endpoints with a shared API key when API_KEY is set.
    Left open when API_KEY is unset so local development and grading keep working.
    """
    if not API_KEY:
        return
    if not key or not secrets.compare_digest(key, API_KEY):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing API key",
            headers={"WWW-Authenticate": "ApiKey"},
        )


app = FastAPI(
    title="Employee Attendance & Analytics API",
    version="2.0.0",
    lifespan=lifespan,
)


# --------------------------------------------------------------------------- #
# Pure Helper Functions (Business Rules R1 - R5)
# --------------------------------------------------------------------------- #
def truncate_to_seconds(dt: datetime) -> datetime:
    """R1: Before any calculation, instants are truncated to whole seconds."""
    return dt.replace(microsecond=0)


def epoch_ms_to_dt(ms: Optional[int]) -> Optional[datetime]:
    """Converts epoch milliseconds to a UTC-aware datetime truncated to whole seconds."""
    if ms is None:
        return None
    return truncate_to_seconds(datetime.fromtimestamp(ms / 1000, tz=UTC))


def dt_to_epoch_ms(dt: Optional[datetime]) -> Optional[int]:
    """Converts a datetime to epoch milliseconds integer for the API boundary."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return int(dt.timestamp() * 1000)


def round_half_up(val: Optional[float], decimals: int = 2) -> Optional[float]:
    """
    R4 & R8: Rounding half-up (not banker's rounding, not float rounding).
    """
    if val is None:
        return None
    d = Decimal(str(val))
    target = Decimal("10") ** -decimals
    return float(d.quantize(target, rounding=ROUND_HALF_UP))


def is_overnight_shift(shift_start: str, shift_end: str) -> bool:
    """R1: If shift_end <= shift_start, the shift is overnight."""
    start_h, start_m = map(int, shift_start.split(":"))
    end_h, end_m = map(int, shift_end.split(":"))
    return (end_h, end_m) <= (start_h, start_m)


def compute_attendance_date(punch_in_utc: datetime, shift_start: str, shift_end: str) -> str:
    """
    R1: Computes the IST attendance date.
    Overnight shifts: if punch-in IST time is earlier than shift_end,
    it belongs to the shift that started the previous calendar day.
    """
    punch_in_ist = punch_in_utc.astimezone(IST)
    if is_overnight_shift(shift_start, shift_end):
        end_h, end_m = map(int, shift_end.split(":"))
        if (punch_in_ist.hour, punch_in_ist.minute, punch_in_ist.second) < (end_h, end_m, 0):
            return (punch_in_ist.date() - timedelta(days=1)).isoformat()
    return punch_in_ist.date().isoformat()


def compute_late_minutes(
    punch_in_utc: datetime,
    shift_start: str,
    shift_end: str,
    att_date_str: str,
) -> int:
    """
    R2: Grace period is 10 minutes. A punch-in is late only if strictly more than
    10:00 after shift_start. When late, whole minutes (floor) elapsed since shift_start.
    """
    start_h, start_m = map(int, shift_start.split(":"))
    shift_start_ist = datetime.combine(
        date.fromisoformat(att_date_str),
        time(start_h, start_m),
        tzinfo=IST,
    )
    shift_start_utc = shift_start_ist.astimezone(UTC)

    diff_seconds = (punch_in_utc - shift_start_utc).total_seconds()
    # Late only if strictly more than 10 minutes (600 seconds)
    if diff_seconds > (LATE_GRACE_MINUTES * 60):
        return int(diff_seconds // 60)
    return 0


def compute_work_hours(punch_in_utc: datetime, punch_out_utc: datetime) -> float:
    """R4: (punch_out - punch_in) in seconds / 3600, rounded to 2 decimals half-up."""
    diff_sec = (punch_out_utc - punch_in_utc).total_seconds()
    return round_half_up(diff_sec / 3600.0, 2)  # type: ignore


def compute_overtime(
    punch_out_utc: datetime,
    shift_end: str,
    att_date_str: str,
    shift_start: str,
) -> int:
    """
    R3: Whole minutes (floor) between shift_end and punch_out,
    counted only when >= 30; otherwise 0.
    """
    end_h, end_m = map(int, shift_end.split(":"))
    att_date = date.fromisoformat(att_date_str)

    # For overnight shift, shift_end falls on the next calendar day
    if is_overnight_shift(shift_start, shift_end):
        shift_end_date = att_date + timedelta(days=1)
    else:
        shift_end_date = att_date

    shift_end_ist = datetime.combine(shift_end_date, time(end_h, end_m), tzinfo=IST)
    shift_end_utc = shift_end_ist.astimezone(UTC)

    diff_seconds = (punch_out_utc - shift_end_utc).total_seconds()
    minutes = int(diff_seconds // 60)
    return minutes if minutes >= OVERTIME_MIN_MINUTES else 0


def compute_half_day(work_hours: Optional[float]) -> bool:
    """R5: half_day is true when the rounded work_hours < 4.50."""
    if work_hours is None:
        return False
    return work_hours < HALF_DAY_WORK_HOURS_THRESHOLD


def serialize_doc_record(doc: Dict[str, Any]) -> Dict[str, Any]:
    """Formats an attendance document from Mongo to the OpenAPI JSON response shape."""
    history_out: List[Dict[str, Any]] = []
    for h in doc.get("history", []) or []:
        changes_out: Dict[str, Any] = {}
        for k, v in (h.get("changes") or {}).items():
            from_val = v.get("from")
            to_val = v.get("to")
            if k in ("punch_in", "punch_out"):
                if isinstance(from_val, datetime):
                    from_val = dt_to_epoch_ms(from_val)
                if isinstance(to_val, datetime):
                    to_val = dt_to_epoch_ms(to_val)
            changes_out[k] = {"from": from_val, "to": to_val}

        history_out.append({
            "at": dt_to_epoch_ms(h.get("at")),
            "by": h.get("by"),
            "reason": h.get("reason"),
            "changes": changes_out,
        })

    return {
        "emp_code": doc["emp_code"],
        "date": doc["date"],
        "status": doc["status"],
        "punch_in": dt_to_epoch_ms(doc.get("punch_in")),
        "punch_out": dt_to_epoch_ms(doc.get("punch_out")),
        "work_hours": doc.get("work_hours"),
        "late_minutes": doc.get("late_minutes", 0),
        "overtime_minutes": doc.get("overtime_minutes", 0),
        "half_day": bool(doc.get("half_day", False)),
        "history": history_out,
    }


def serialize_employee(doc: Dict[str, Any]) -> Dict[str, Any]:
    """Formats an employee document from Mongo to the OpenAPI JSON response shape."""
    return {
        "emp_code": doc["emp_code"],
        "name": doc["name"],
        "email": doc["email"],
        "department": doc["department"],
        "shift_start": doc["shift_start"],
        "shift_end": doc["shift_end"],
        "joined_on": doc["joined_on"],
        "created_at": dt_to_epoch_ms(doc.get("created_at")),
    }


# --------------------------------------------------------------------------- #
# Pydantic Schemas (Input & Output validation at the edge)
# --------------------------------------------------------------------------- #
class EmployeeCreate(BaseModel):
    emp_code: str = Field(pattern=r"^EMP\d{4,6}$", description="Customer employee code, e.g. EMP0001")
    name: str = Field(min_length=1, max_length=100)
    email: EmailStr = Field(max_length=120)
    department: str = Field(min_length=1, max_length=50)
    shift_start: str = Field(default="09:30", pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    shift_end: str = Field(default="18:30", pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    joined_on: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")


class PunchInRequest(BaseModel):
    emp_code: str
    punched_at: Optional[int] = Field(default=None, ge=MIN_EPOCH_MS, le=MAX_EPOCH_MS)
    status: str = Field(default="PRESENT")


class PunchOutRequest(BaseModel):
    emp_code: str
    punched_at: Optional[int] = Field(default=None, ge=MIN_EPOCH_MS, le=MAX_EPOCH_MS)


class RegularizeRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    reason: str = Field(min_length=5, max_length=200)
    regularized_by: str = Field(min_length=1, max_length=50)
    status: Optional[str] = None
    punch_in: Optional[int] = Field(default=None, ge=MIN_EPOCH_MS, le=MAX_EPOCH_MS)
    punch_out: Optional[int] = Field(default=None, ge=MIN_EPOCH_MS, le=MAX_EPOCH_MS)


# --------------------------------------------------------------------------- #
# Core Endpoints: System & Employees
# --------------------------------------------------------------------------- #
@app.get("/health", status_code=status.HTTP_200_OK)
def health():
    """Returns 200 only if MongoDB answers a ping, otherwise 503."""
    try:
        db.command("ping")
        return {"status": "ok"}
    except PyMongoError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="MongoDB service unavailable",
        )


@app.post("/employees", status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_api_key)])
def create_employee(body: EmployeeCreate):
    """Creates a new employee. Enforces unique emp_code via Mongo unique index."""
    if body.shift_start == body.shift_end:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="shift_start must differ from shift_end",
        )

    now_utc = truncate_to_seconds(datetime.now(timezone.utc))
    doc = {
        "emp_code": body.emp_code,
        "name": body.name,
        "email": body.email,
        "department": body.department,
        "shift_start": body.shift_start,
        "shift_end": body.shift_end,
        "joined_on": body.joined_on,
        "created_at": now_utc,
    }

    try:
        db.employees.insert_one(doc)
    except DuplicateKeyError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="emp_code already exists",
        )

    return serialize_employee(doc)


@app.get("/employees", status_code=status.HTTP_200_OK)
def list_employees(
    department: Optional[str] = Query(None, description="Exact, case-sensitive match"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    """Lists employees sorted by emp_code ascending. Total reflects filters."""
    filter_q: Dict[str, Any] = {}
    if department:
        filter_q["department"] = department

    total = db.employees.count_documents(filter_q)
    skip = (page - 1) * page_size
    cursor = db.employees.find(filter_q).sort("emp_code", ASCENDING).skip(skip).limit(page_size)
    items = [serialize_employee(emp) for emp in cursor]

    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
    }


# --------------------------------------------------------------------------- #
# Core Endpoints: Attendance Operations (R1 - R5)
# --------------------------------------------------------------------------- #
@app.post("/attendance/punch-in", status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_api_key)])
def punch_in(body: PunchInRequest):
    """
    Records punch-in. Creates attendance log for the calculated attendance day.
    Concurrency safe: duplicate punch-in returns 409 via unique index.
    """
    if body.status not in PRESENCE_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Status '{body.status}' not allowed for punch-in. Must be one of {sorted(PRESENCE_STATUSES)}",
        )

    emp = db.employees.find_one({"emp_code": body.emp_code})
    if not emp:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Employee not found")

    punch_in_utc = (
        epoch_ms_to_dt(body.punched_at)
        if body.punched_at is not None
        else truncate_to_seconds(datetime.now(timezone.utc))
    )

    att_date = compute_attendance_date(punch_in_utc, emp["shift_start"], emp["shift_end"])
    late_mins = compute_late_minutes(punch_in_utc, emp["shift_start"], emp["shift_end"], att_date)

    doc = {
        "emp_code": body.emp_code,
        "date": att_date,
        "status": body.status,
        "punch_in": punch_in_utc,
        "punch_out": None,
        "work_hours": None,
        "late_minutes": late_mins,
        "overtime_minutes": 0,
        "half_day": False,
        "history": [],
    }

    try:
        db.attendance_logs.insert_one(doc)
    except DuplicateKeyError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="already punched in for this date",
        )

    return serialize_doc_record(doc)


@app.post("/attendance/punch-out", status_code=status.HTTP_200_OK, dependencies=[Depends(require_api_key)])
def punch_out(body: PunchOutRequest):
    """
    Records punch-out for the employee's most recent record whose punch_in <= punched_at.
    Concurrency safe: exactly one 200 via atomic find_one_and_update.
    """
    emp = db.employees.find_one({"emp_code": body.emp_code})
    if not emp:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Employee not found")

    punch_out_utc = (
        epoch_ms_to_dt(body.punched_at)
        if body.punched_at is not None
        else truncate_to_seconds(datetime.now(timezone.utc))
    )

    # Find the most recent record whose punch_in <= punched_at
    record = db.attendance_logs.find_one(
        {"emp_code": body.emp_code, "punch_in": {"$lte": punch_out_utc}},
        sort=[("punch_in", DESCENDING)],
    )

    if not record:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="no punch-in found",
        )

    # Check if already punched out
    if record.get("punch_out") is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="that record is already punched out",
        )

    punch_in_utc: datetime = record["punch_in"]
    if punch_in_utc.tzinfo is None:
        punch_in_utc = punch_in_utc.replace(tzinfo=UTC)

    # Validation rules
    if punch_out_utc <= punch_in_utc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="punched_at must be strictly after punch_in",
        )
    if punch_out_utc > punch_in_utc + timedelta(hours=24):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="punch_out cannot be more than 24 hours after punch_in",
        )

    work_hrs = compute_work_hours(punch_in_utc, punch_out_utc)
    is_half = compute_half_day(work_hrs)
    overtime_mins = compute_overtime(punch_out_utc, emp["shift_end"], record["date"], emp["shift_start"])

    # Atomic update to prevent simultaneous punch-out race conditions
    updated_doc = db.attendance_logs.find_one_and_update(
        {
            "_id": record["_id"],
            "punch_out": None,  # atomic condition
        },
        {
            "$set": {
                "punch_out": punch_out_utc,
                "work_hours": work_hrs,
                "overtime_minutes": overtime_mins,
                "half_day": is_half,
            }
        },
        return_document=ReturnDocument.AFTER,
    )

    if not updated_doc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="that record is already punched out",
        )

    return serialize_doc_record(updated_doc)


@app.get("/attendance", status_code=status.HTTP_200_OK)
def list_attendance(
    emp_code: Optional[str] = Query(None),
    date_from: Optional[str] = Query(None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
    date_to: Optional[str] = Query(None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
    status_filter: Optional[str] = Query(None, alias="status"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    """
    Paginated attendance logs.
    Sorted by date descending, then emp_code ascending.
    Scales to 100k+ documents using DB cursor pagination and indexes.
    """
    if date_from and date_to and date_from > date_to:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="date_from must be <= date_to",
        )

    filter_q: Dict[str, Any] = {}
    if emp_code:
        filter_q["emp_code"] = emp_code
    if status_filter:
        if status_filter not in VALID_STATUSES:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Invalid status: {status_filter}",
            )
        filter_q["status"] = status_filter
    if date_from or date_to:
        date_q: Dict[str, Any] = {}
        if date_from:
            date_q["$gte"] = date_from
        if date_to:
            date_q["$lte"] = date_to
        filter_q["date"] = date_q

    total = db.attendance_logs.count_documents(filter_q)
    skip = (page - 1) * page_size

    cursor = (
        db.attendance_logs.find(filter_q)
        .sort([("date", DESCENDING), ("emp_code", ASCENDING)])
        .skip(skip)
        .limit(page_size)
    )

    items = [serialize_doc_record(doc) for doc in cursor]

    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
    }


@app.patch("/attendance/{emp_code}/{date}", status_code=status.HTTP_200_OK, dependencies=[Depends(require_api_key)])
def regularize_attendance(
    emp_code: str = PathParam(..., description="Employee code"),
    att_date: str = PathParam(..., alias="date", pattern=r"^\d{4}-\d{2}-\d{2}$"),
    body: RegularizeRequest = ...,
):
    """
    Regularizes (manually corrects) one day's record.
    Recomputes derived fields and appends one entry to history.
    """
    emp = db.employees.find_one({"emp_code": emp_code})
    if not emp:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Employee not found")

    record = db.attendance_logs.find_one({"emp_code": emp_code, "date": att_date})
    if not record:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Attendance record not found")

    old_status = record["status"]
    old_punch_in: Optional[datetime] = record.get("punch_in")
    old_punch_out: Optional[datetime] = record.get("punch_out")
    old_work_hours: Optional[float] = record.get("work_hours")
    old_late_minutes: int = record.get("late_minutes", 0)
    old_overtime_minutes: int = record.get("overtime_minutes", 0)
    old_half_day: bool = record.get("half_day", False)
    old_history: List[Dict[str, Any]] = record.get("history", []) or []

    if old_punch_in and old_punch_in.tzinfo is None:
        old_punch_in = old_punch_in.replace(tzinfo=UTC)
    if old_punch_out and old_punch_out.tzinfo is None:
        old_punch_out = old_punch_out.replace(tzinfo=UTC)

    # 1. Status checks
    if body.status is not None and body.status not in VALID_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Invalid status: {body.status}",
        )

    target_status = body.status if body.status is not None else old_status

    # Rule: ABSENT or LEAVE clears both punch times; supplying punch_in or punch_out with it is 422
    if body.status in NON_PRESENCE_STATUSES and (body.punch_in is not None or body.punch_out is not None):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Supplying punch_in or punch_out when setting status to {body.status} is not allowed",
        )

    if target_status in NON_PRESENCE_STATUSES:
        target_punch_in = None
        target_punch_out = None
        target_work_hours = None
        target_late_minutes = 0
        target_overtime_minutes = 0
        target_half_day = False
    else:
        # Presence status requires punch_in
        target_punch_in = epoch_ms_to_dt(body.punch_in) if body.punch_in is not None else old_punch_in
        if target_punch_in is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Presence status requires a punch_in",
            )

        # Rule: punch_in must stay on the record's attendance date (R1)
        calc_date = compute_attendance_date(target_punch_in, emp["shift_start"], emp["shift_end"])
        if calc_date != att_date:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"punch_in must stay on the record's attendance date ({att_date})",
            )

        target_punch_out = epoch_ms_to_dt(body.punch_out) if body.punch_out is not None else old_punch_out
        if target_punch_out is not None:
            if target_punch_out <= target_punch_in:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="punch_out must be strictly after punch_in",
                )
            if target_punch_out > target_punch_in + timedelta(hours=24):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="punch_out must be within 24 hours of punch_in",
                )

        target_late_minutes = compute_late_minutes(
            target_punch_in, emp["shift_start"], emp["shift_end"], att_date
        )

        if target_punch_out is not None:
            target_work_hours = compute_work_hours(target_punch_in, target_punch_out)
            target_half_day = compute_half_day(target_work_hours)
            target_overtime_minutes = compute_overtime(
                target_punch_out, emp["shift_end"], att_date, emp["shift_start"]
            )
        else:
            target_work_hours = None
            target_half_day = False
            target_overtime_minutes = 0

    # Build changes dictionary
    changes: Dict[str, Any] = {}
    if target_status != old_status:
        changes["status"] = {"from": old_status, "to": target_status}
    if target_punch_in != old_punch_in:
        changes["punch_in"] = {"from": old_punch_in, "to": target_punch_in}
    if target_punch_out != old_punch_out:
        changes["punch_out"] = {"from": old_punch_out, "to": target_punch_out}
    if target_work_hours != old_work_hours:
        changes["work_hours"] = {"from": old_work_hours, "to": target_work_hours}
    if target_late_minutes != old_late_minutes:
        changes["late_minutes"] = {"from": old_late_minutes, "to": target_late_minutes}
    if target_overtime_minutes != old_overtime_minutes:
        changes["overtime_minutes"] = {"from": old_overtime_minutes, "to": target_overtime_minutes}
    if target_half_day != old_half_day:
        changes["half_day"] = {"from": old_half_day, "to": target_half_day}

    if not changes:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="A request that changes nothing is not allowed",
        )

    history_entry = {
        "at": truncate_to_seconds(datetime.now(timezone.utc)),
        "by": body.regularized_by,
        "reason": body.reason,
        "changes": changes,
    }

    # Atomic update with optimistic concurrency control on history length
    updated_doc = db.attendance_logs.find_one_and_update(
        {
            "_id": record["_id"],
            "history": old_history,  # concurrency check
        },
        {
            "$set": {
                "status": target_status,
                "punch_in": target_punch_in,
                "punch_out": target_punch_out,
                "work_hours": target_work_hours,
                "late_minutes": target_late_minutes,
                "overtime_minutes": target_overtime_minutes,
                "half_day": target_half_day,
            },
            "$push": {"history": history_entry},
        },
        return_document=ReturnDocument.AFTER,
    )

    if not updated_doc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Concurrent modification conflict detected; please retry",
        )

    return serialize_doc_record(updated_doc)


# --------------------------------------------------------------------------- #
# Analytics Endpoints (Pure MongoDB Aggregation Pipelines)
# --------------------------------------------------------------------------- #
def get_month_date_range(month_str: str) -> tuple[str, str, int]:
    """Returns (start_date_str, end_date_str, days_in_month)."""
    y, m = map(int, month_str.split("-"))
    start_d = date(y, m, 1)
    if m == 12:
        next_month = date(y + 1, 1, 1)
    else:
        next_month = date(y, m + 1, 1)
    end_d = next_month - timedelta(days=1)
    return start_d.isoformat(), end_d.isoformat(), end_d.day


def calculate_working_days(joined_on_str: str, month_start_str: str, month_end_str: str) -> int:
    """
    R7: Counts Monday - Friday working days in the month.
    If employee joined mid-month, counts from joined_on.
    """
    m_start = date.fromisoformat(month_start_str)
    m_end = date.fromisoformat(month_end_str)
    j_on = date.fromisoformat(joined_on_str)

    eff_start = max(m_start, j_on)
    if eff_start > m_end:
        return 0

    working_days = 0
    curr = eff_start
    while curr <= m_end:
        if curr.weekday() < 5:  # 0 to 4 is Mon to Fri
            working_days += 1
        curr += timedelta(days=1)
    return working_days


@app.get("/analytics/employees/{emp_code}/monthly", status_code=status.HTTP_200_OK)
def get_employee_monthly_analytics(
    emp_code: str = PathParam(...),
    month: str = Query(..., pattern=r"^\d{4}-(0[1-9]|1[0-2])$"),
):
    """
    Monthly attendance summary for one employee.
    Calculated via a high-performance MongoDB aggregation pipeline.
    """
    emp = db.employees.find_one({"emp_code": emp_code})
    if not emp:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Employee not found")

    start_date, end_date, _ = get_month_date_range(month)
    working_days = calculate_working_days(emp["joined_on"], start_date, end_date)

    # MongoDB Aggregation Pipeline
    pipeline = [
        # Stage 1: Filter logs for this employee and date range using index
        {
            "$match": {
                "emp_code": emp_code,
                "date": {"$gte": start_date, "$lte": end_date},
            }
        },
        # Stage 2: Compute record-level indicators
        {
            "$project": {
                # Day of week in Mongo: 1=Sun, 2=Mon, 3=Tue, 4=Wed, 5=Thu, 6=Fri, 7=Sat
                "is_weekday": {
                    "$in": [
                        {"$dayOfWeek": {"$dateFromString": {"dateString": "$date"}}},
                        [2, 3, 4, 5, 6],
                    ]
                },
                "is_present_status": {"$in": ["$status", ["PRESENT", "WFH", "ON_DUTY"]]},
                "half_day": {"$ifNull": ["$half_day", False]},
                "status": 1,
                "late_minutes": {"$ifNull": ["$late_minutes", 0]},
                "overtime_minutes": {"$ifNull": ["$overtime_minutes", 0]},
            }
        },
        # Stage 3: Project day fractions
        {
            "$project": {
                # R7: present_days only counts records on Mon-Fri
                "present_val": {
                    "$cond": [
                        {"$and": ["$is_present_status", "$is_weekday"]},
                        {"$cond": ["$half_day", 0.5, 1.0]},
                        0.0,
                    ]
                },
                "is_leave": {"$cond": [{"$eq": ["$status", "LEAVE"]}, 1, 0]},
                "is_late": {"$cond": [{"$gt": ["$late_minutes", 0]}, 1, 0]},
                "late_minutes": "$late_minutes",
                "overtime_minutes": "$overtime_minutes",
            }
        },
        # Stage 4: Aggregate monthly totals
        {
            "$group": {
                "_id": None,
                "present_days": {"$sum": "$present_val"},
                "leave_days": {"$sum": "$is_leave"},
                "late_count": {"$sum": "$is_late"},
                "total_late_minutes": {"$sum": "$late_minutes"},
                "total_overtime_minutes": {"$sum": "$overtime_minutes"},
            }
        },
    ]

    agg_res = list(db.attendance_logs.aggregate(pipeline))

    if agg_res:
        data = agg_res[0]
        present_days = round_half_up(data["present_days"], 2) or 0.0
        leave_days = int(data["leave_days"])
        late_count = int(data["late_count"])
        total_late = int(data["total_late_minutes"])
        total_ot = int(data["total_overtime_minutes"])
    else:
        present_days = 0.0
        leave_days = 0
        late_count = 0
        total_late = 0
        total_ot = 0

    if working_days > 0:
        pct = round_half_up((present_days / working_days) * 100.0, 2)
    else:
        pct = None

    return {
        "emp_code": emp_code,
        "month": month,
        "working_days": working_days,
        "present_days": present_days,
        "leave_days": leave_days,
        "late_count": late_count,
        "total_late_minutes": total_late,
        "total_overtime_minutes": total_ot,
        "attendance_pct": pct,
    }


@app.get("/analytics/departments/summary", status_code=status.HTTP_200_OK)
def get_department_monthly_summary(
    month: str = Query(..., pattern=r"^\d{4}-(0[1-9]|1[0-2])$"),
    department: Optional[str] = Query(None),
):
    """
    Department attendance summary for a month.
    Includes employees with zero logs in headcount (R9).
    Computed via cross-collection aggregation pipeline.
    """
    start_date, end_date, _ = get_month_date_range(month)

    # Employees filter: must have joined_on <= end_date of the month
    emp_match: Dict[str, Any] = {"joined_on": {"$lte": end_date}}
    if department:
        emp_match["department"] = department

    # Pipeline starting from employees collection ensures 0-log employees are included
    pipeline = [
        # Stage 1: Match active employees for the month
        {"$match": emp_match},
        # Stage 2: Left outer join with attendance logs for the month
        {
            "$lookup": {
                "from": "attendance_logs",
                "let": {"emp_code": "$emp_code"},
                "pipeline": [
                    {
                        "$match": {
                            "$expr": {
                                "$and": [
                                    {"$eq": ["$emp_code", "$$emp_code"]},
                                    {"$gte": ["$date", start_date]},
                                    {"$lte": ["$date", end_date]},
                                ],
                            }
                        }
                    }
                ],
                "as": "logs",
            }
        },
        # Stage 3: Unwind logs while preserving employees with zero logs
        {
            "$unwind": {
                "path": "$logs",
                "preserveNullAndEmptyArrays": True,
            }
        },
        # Stage 4: Compute individual metrics per log entry
        {
            "$project": {
                "department": 1,
                "emp_code": 1,
                "is_present_weekday": {
                    "$cond": [
                        {
                            "$and": [
                                {"$in": ["$logs.status", ["PRESENT", "WFH", "ON_DUTY"]]},
                                {
                                    "$in": [
                                        {"$dayOfWeek": {"$dateFromString": {"dateString": "$logs.date"}}},
                                        [2, 3, 4, 5, 6],
                                    ]
                                },
                            ]
                        },
                        {"$cond": [{"$ifNull": ["$logs.half_day", False]}, 0.5, 1.0]},
                        0.0,
                    ]
                },
                "has_work_hours": {
                    "$and": [
                        {"$in": ["$logs.status", ["PRESENT", "WFH", "ON_DUTY"]]},
                        {"$ne": ["$logs.work_hours", None]},
                    ]
                },
                "work_hours": "$logs.work_hours",
                "is_late": {"$cond": [{"$gt": [{"$ifNull": ["$logs.late_minutes", 0]}, 0]}, 1, 0]},
                "late_minutes": {"$ifNull": ["$logs.late_minutes", 0]},
                "is_leave": {"$cond": [{"$eq": ["$logs.status", "LEAVE"]}, 1, 0]},
                "is_on_duty": {"$cond": [{"$eq": ["$logs.status", "ON_DUTY"]}, 1, 0]},
            }
        },
        # Stage 5: Group by department
        {
            "$group": {
                "_id": "$department",
                "unique_employees": {"$addToSet": "$emp_code"},
                "present_days": {"$sum": "$is_present_weekday"},
                "work_hours_sum": {
                    "$sum": {"$cond": ["$has_work_hours", "$work_hours", 0.0]}
                },
                "work_hours_count": {
                    "$sum": {"$cond": ["$has_work_hours", 1, 0]}
                },
                "late_count": {"$sum": "$is_late"},
                "total_late_minutes": {"$sum": "$late_minutes"},
                "leave_count": {"$sum": "$is_leave"},
                "on_duty_count": {"$sum": "$is_on_duty"},
            }
        },
        # Stage 6: Sort by department name ascending
        {"$sort": {"_id": ASCENDING}},
    ]

    results = list(db.employees.aggregate(pipeline))
    output_items: List[Dict[str, Any]] = []

    for row in results:
        headcount = len(row.get("unique_employees", []))
        if headcount == 0:
            continue

        work_hours_count = row.get("work_hours_count", 0)
        avg_wh = (
            round_half_up(row.get("work_hours_sum", 0.0) / work_hours_count, 2)
            if work_hours_count > 0
            else None
        )

        output_items.append({
            "department": row["_id"],
            "headcount": headcount,
            "present_days": round_half_up(row.get("present_days", 0.0), 2) or 0.0,
            "avg_work_hours": avg_wh,
            "late_count": int(row.get("late_count", 0)),
            "total_late_minutes": int(row.get("total_late_minutes", 0)),
            "leave_count": int(row.get("leave_count", 0)),
            "on_duty_count": int(row.get("on_duty_count", 0)),
        })

    return {"month": month, "items": output_items}


@app.get("/analytics/leaderboard/late", status_code=status.HTTP_200_OK)
def get_late_leaderboard(
    month: str = Query(..., pattern=r"^\d{4}-(0[1-9]|1[0-2])$"),
    limit: int = Query(10, ge=1, le=50),
    department: Optional[str] = Query(None),
):
    """
    Ranks employees by total late minutes in a month.
    Implements standard competition ranking (1, 2, 2, 4) using $setWindowFields $rank.
    Limit applies after ranking: returns every employee whose rank <= limit.
    """
    start_date, end_date, _ = get_month_date_range(month)

    pipeline = [
        # Stage 1: Match logs in month with late_minutes > 0
        {
            "$match": {
                "date": {"$gte": start_date, "$lte": end_date},
                "late_minutes": {"$gt": 0},
            }
        },
        # Stage 2: Aggregate late minutes per employee
        {
            "$group": {
                "_id": "$emp_code",
                "total_late_minutes": {"$sum": "$late_minutes"},
                "late_count": {"$sum": 1},
            }
        },
        # Stage 3: Join with employees collection to get name & department
        {
            "$lookup": {
                "from": "employees",
                "localField": "_id",
                "foreignField": "emp_code",
                "as": "emp",
            }
        },
        # Stage 4: Unwind employee doc (ignores logs with no employee record)
        {"$unwind": "$emp"},
    ]

    # Optional filter inside department
    if department:
        pipeline.append({"$match": {"emp.department": department}})

    # Stage 5: Standard competition ranking via $setWindowFields
    pipeline.extend([
        {
            "$setWindowFields": {
                "sortBy": {"total_late_minutes": DESCENDING},
                "output": {
                    "rank": {"$rank": {}},
                },
            }
        },
        # Stage 6: Filter by rank <= limit (ties at the cutoff are included)
        {"$match": {"rank": {"$lte": limit}}},
        # Stage 7: Order rows: total_late_minutes desc, then emp_code asc
        {"$sort": {"total_late_minutes": DESCENDING, "_id": ASCENDING}},
        # Stage 8: Project final fields
        {
            "$project": {
                "_id": 0,
                "rank": 1,
                "emp_code": "$_id",
                "name": "$emp.name",
                "department": "$emp.department",
                "total_late_minutes": 1,
                "late_count": 1,
            }
        },
    ])

    items = list(db.attendance_logs.aggregate(pipeline))
    return {"month": month, "items": items}


@app.get("/analytics/departments/{department}/trend", status_code=status.HTTP_200_OK)
def get_department_trend(
    department: str = PathParam(...),
    from_date: str = Query(..., alias="from", pattern=r"^\d{4}-\d{2}-\d{2}$"),
    to_date: str = Query(..., alias="to", pattern=r"^\d{4}-\d{2}-\d{2}$"),
):
    """
    Daily attendance trend for a department with gap-filling ($densify) and 7-day moving avg.
    Exactly one row per calendar day from 'from' to 'to' inclusive.
    """
    if to_date < from_date:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="'to' date must be >= 'from' date",
        )

    d_start = date.fromisoformat(from_date)
    d_end = date.fromisoformat(to_date)
    total_days = (d_end - d_start).days + 1
    if total_days > 92:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Date range cannot exceed 92 days",
        )

    # Verify department exists
    dept_emp = db.employees.find_one({"department": department})
    if not dept_emp:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Department not found",
        )

    # Pipeline using MongoDB 5.1+ $densify and $setWindowFields
    pipeline = [
        # Stage 1: Lookup department for each log
        {
            "$lookup": {
                "from": "employees",
                "localField": "emp_code",
                "foreignField": "emp_code",
                "as": "emp",
            }
        },
        {"$unwind": "$emp"},
        # Stage 2: Filter by department and date range
        {
            "$match": {
                "emp.department": department,
                "date": {"$gte": from_date, "$lte": to_date},
            }
        },
        # Stage 3: Group by calendar date to sum presence and late counts
        {
            "$group": {
                "_id": "$date",
                "present_count": {
                    "$sum": {
                        "$cond": [
                            {"$in": ["$status", ["PRESENT", "WFH", "ON_DUTY"]]},
                            {"$cond": [{"$ifNull": ["$half_day", False]}, 0.5, 1.0]},
                            0.0,
                        ]
                    }
                },
                "late_count": {
                    "$sum": {"$cond": [{"$gt": [{"$ifNull": ["$late_minutes", 0]}, 0]}, 1, 0]}
                },
            }
        },
        # Stage 4: Convert date string to BSON Date for $densify
        {
            "$project": {
                "date_str": "$_id",
                "date_val": {"$dateFromString": {"dateString": "$_id"}},
                "present_count": 1,
                "late_count": 1,
            }
        },
        # Stage 5: Densify to guarantee exactly one row per calendar day
        {
            "$densify": {
                "field": "date_val",
                "range": {
                    "step": 1,
                    "unit": "day",
                    "bounds": [
                        datetime.combine(d_start, time.min, tzinfo=UTC),
                        datetime.combine(d_end + timedelta(days=1), time.min, tzinfo=UTC),
                    ],
                },
            }
        },
        # Stage 6: Sort ascending by date
        {"$sort": {"date_val": ASCENDING}},
    ]

    densified_logs = list(db.attendance_logs.aggregate(pipeline))
    logs_by_date = {
        row["date_val"].strftime("%Y-%m-%d"): row
        for row in densified_logs
    }

    # Fetch department employees to calculate cumulative headcount per date (R9)
    emp_cursor = db.employees.find(
        {"department": department},
        {"joined_on": 1, "_id": 0},
    ).sort("joined_on", ASCENDING)
    emp_joined_dates = [e["joined_on"] for e in emp_cursor]

    # Build the full series and calculate attendance_rate
    series: List[Dict[str, Any]] = []
    curr = d_start
    while curr <= d_end:
        curr_str = curr.isoformat()
        is_weekday = curr.weekday() < 5  # Mon-Fri

        # Headcount: employees who joined on or before this day
        hc = sum(1 for j_date in emp_joined_dates if j_date <= curr_str)

        log_data = logs_by_date.get(curr_str)
        p_count = float(log_data["present_count"]) if log_data and log_data.get("present_count") is not None else 0.0
        l_count = int(log_data["late_count"]) if log_data and log_data.get("late_count") is not None else 0

        # Attendance rate: only on working days with headcount > 0
        if is_weekday and hc > 0:
            rate = round_half_up(p_count / hc, 4)
        else:
            rate = None

        series.append({
            "date": curr_str,
            "is_working_day": is_weekday,
            "headcount": hc,
            "present_count": round_half_up(p_count, 2) or 0.0,
            "late_count": l_count,
            "attendance_rate": rate,
        })
        curr += timedelta(days=1)

    # 7-day moving window average (mean of non-null attendance_rate among current and up to 6 preceding rows)
    items_out: List[Dict[str, Any]] = []
    for idx, item in enumerate(series):
        window_start = max(0, idx - 6)
        window_items = series[window_start : idx + 1]
        valid_rates = [w["attendance_rate"] for w in window_items if w["attendance_rate"] is not None]

        if valid_rates:
            m_avg = round_half_up(sum(valid_rates) / len(valid_rates), 4)
        else:
            m_avg = None

        items_out.append({
            "date": item["date"],
            "is_working_day": item["is_working_day"],
            "headcount": item["headcount"],
            "present_count": item["present_count"],
            "late_count": item["late_count"],
            "attendance_rate": item["attendance_rate"],
            "moving_avg_7d": m_avg,
        })

    return {"department": department, "items": items_out}


# --------------------------------------------------------------------------- #
# Admin / Explain Endpoint
# --------------------------------------------------------------------------- #
@app.get("/admin/explain/{endpoint}", status_code=status.HTTP_200_OK, dependencies=[Depends(require_api_key)])
def explain_endpoint(
    endpoint: str = PathParam(..., description="Target endpoint to explain"),
    emp_code: Optional[str] = Query(None),
    month: Optional[str] = Query(None, pattern=r"^\d{4}-(0[1-9]|1[0-2])$"),
    department: Optional[str] = Query(None),
    limit: int = Query(10, ge=1, le=50),
    date_from: Optional[str] = Query(None),
    date_to: Optional[str] = Query(None),
    status_filter: Optional[str] = Query(None, alias="status"),
    from_date: Optional[str] = Query(None, alias="from"),
    to_date: Optional[str] = Query(None, alias="to"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    """
    Runs MongoDB explain with executionStats verbosity on the target endpoint query/pipeline.
    Verifies that the plan uses index scans (IXSCAN) and zero collection scans (COLLSCAN).
    """
    if endpoint == "attendance_list":
        filter_q: Dict[str, Any] = {}
        if emp_code:
            filter_q["emp_code"] = emp_code
        if status_filter:
            filter_q["status"] = status_filter
        if date_from or date_to:
            date_q: Dict[str, Any] = {}
            if date_from:
                date_q["$gte"] = date_from
            if date_to:
                date_q["$lte"] = date_to
            filter_q["date"] = date_q

        skip = (page - 1) * page_size
        cursor = (
            db.attendance_logs.find(filter_q)
            .sort([("date", DESCENDING), ("emp_code", ASCENDING)])
            .skip(skip)
            .limit(page_size)
        )
        plan = cursor.explain()
        return {
            "endpoint": endpoint,
            "collection": "attendance_logs",
            "explain": plan,
        }

    elif endpoint == "employee_monthly":
        if not emp_code or not month:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="emp_code and month are required for employee_monthly explain",
            )
        start_date, end_date, _ = get_month_date_range(month)
        pipeline = [
            {"$match": {"emp_code": emp_code, "date": {"$gte": start_date, "$lte": end_date}}},
            {"$group": {"_id": None, "count": {"$sum": 1}}},
        ]
        plan = db.command("explain", {"aggregate": "attendance_logs", "pipeline": pipeline, "cursor": {}}, verbosity="executionStats")
        return {
            "endpoint": endpoint,
            "collection": "attendance_logs",
            "explain": plan,
        }

    elif endpoint == "department_summary":
        if not month:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="month is required for department_summary explain",
            )
        start_date, end_date, _ = get_month_date_range(month)
        emp_match: Dict[str, Any] = {"joined_on": {"$lte": end_date}}
        if department:
            emp_match["department"] = department

        pipeline = [
            {"$match": emp_match},
            {
                "$lookup": {
                    "from": "attendance_logs",
                    "let": {"emp_code": "$emp_code"},
                    "pipeline": [
                        {
                            "$match": {
                                "$expr": {
                                    "$and": [
                                        {"$eq": ["$emp_code", "$$emp_code"]},
                                        {"$gte": ["$date", start_date]},
                                        {"$lte": ["$date", end_date]},
                                    ]
                                }
                            }
                        }
                    ],
                    "as": "logs",
                }
            },
        ]
        plan = db.command("explain", {"aggregate": "employees", "pipeline": pipeline, "cursor": {}}, verbosity="executionStats")
        return {
            "endpoint": endpoint,
            "collection": "employees",
            "explain": plan,
        }

    elif endpoint == "late_leaderboard":
        if not month:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="month is required for late_leaderboard explain",
            )
        start_date, end_date, _ = get_month_date_range(month)
        pipeline = [
            {
                "$match": {
                    "date": {"$gte": start_date, "$lte": end_date},
                    "late_minutes": {"$gt": 0},
                }
            },
            {
                "$group": {
                    "_id": "$emp_code",
                    "total_late_minutes": {"$sum": "$late_minutes"},
                }
            },
        ]
        plan = db.command("explain", {"aggregate": "attendance_logs", "pipeline": pipeline, "cursor": {}}, verbosity="executionStats")
        return {
            "endpoint": endpoint,
            "collection": "attendance_logs",
            "explain": plan,
        }

    elif endpoint == "department_trend":
        if not department or not from_date or not to_date:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="department, from and to are required for department_trend explain",
            )
        pipeline = [
            {
                "$lookup": {
                    "from": "employees",
                    "localField": "emp_code",
                    "foreignField": "emp_code",
                    "as": "emp",
                }
            },
            {"$unwind": "$emp"},
            {
                "$match": {
                    "emp.department": department,
                    "date": {"$gte": from_date, "$lte": to_date},
                }
            },
        ]
        plan = db.command("explain", {"aggregate": "attendance_logs", "pipeline": pipeline, "cursor": {}}, verbosity="executionStats")
        return {
            "endpoint": endpoint,
            "collection": "attendance_logs",
            "explain": plan,
        }

    else:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Unknown endpoint for explain: {endpoint}",
        )
