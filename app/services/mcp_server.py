"""
TAMS Model Context Protocol (MCP) Server.

Exposes TAMS coaching center operations (students, bulk student import from
sheet photos, batches, fees, payments, attendance, tests, lessons, homework,
expenses, analytics, and backups) over standard MCP JSON-RPC 2.0 stdio transport.

Strict stdio hygiene:
- All JSON-RPC protocol messages are written exclusively to ``sys.stdout``.
- All logs and redirected prints during tool execution go to ``sys.stderr``
  and ``DATA_DIR / "tams_mcp.log"``.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import sys
from typing import Any, Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database.connection import DATA_DIR, SessionLocal
from app.database.init_db import init_database
from app.database.models.batch import Batch
from app.database.models.student import Student
from app.services import (
    analytics_service,
    attendance_service,
    backup_service,
    batch_service,
    dashboard_service,
    expense_service,
    fee_service,
    lesson_service,
    student_service,
    test_service,
)
from app import __version__

SUPPORTED_PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = "2024-11-05"

logger = logging.getLogger("tams.mcp")


def configure_mcp_logging() -> None:
    """Configure MCP logging to file and stderr (never stdout)."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    log_path = DATA_DIR / "tams_mcp.log"
    root = logging.getLogger()
    if not root.handlers:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            handlers=[
                RotatingFileHandler(
                    str(log_path),
                    maxBytes=2 * 1024 * 1024,
                    backupCount=2,
                    encoding="utf-8",
                ),
                logging.StreamHandler(sys.stderr),
            ],
        )


def get_mcp_launch_command() -> tuple[str, list[str]]:
    """
    Return the command and argument list to launch the TAMS MCP server
    in the current runtime (frozen PyInstaller executable or Python source).
    """
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        mcp_exe = exe_dir / ("TAMS-MCP.exe" if sys.platform == "win32" else "TAMS-MCP")
        if mcp_exe.exists():
            return str(mcp_exe), []
        return str(Path(sys.executable).resolve()), ["--mcp"]

    project_root = Path(__file__).resolve().parents[2]
    mcp_script = project_root / "tams_mcp_main.py"
    return sys.executable, [str(mcp_script)]


def get_mcp_client_config(server_name: str = "tams") -> dict[str, Any]:
    """
    Build a ready-to-paste ``mcpServers`` configuration dictionary compatible
    with Claude Desktop, Cursor, Antigravity, and standard MCP clients.
    """
    command, args = get_mcp_launch_command()
    entry: dict[str, Any] = {"command": command}
    if args:
        entry["args"] = args
    return {"mcpServers": {server_name: entry}}


# ---------------------------------------------------------------------------
# Parsing & Serialization Helpers
# ---------------------------------------------------------------------------


def _parse_date(value: Any, field_name: str = "date") -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    text = str(value).strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"Invalid {field_name} '{value}'. Expected YYYY-MM-DD.")


def _parse_time(value: Any, field_name: str = "time") -> time | None:
    if value is None or value == "":
        return None
    if isinstance(value, time):
        return value
    text = str(value).strip()
    for fmt in ("%H:%M", "%H:%M:%S", "%I:%M %p"):
        try:
            return datetime.strptime(text, fmt).time()
        except ValueError:
            continue
    raise ValueError(f"Invalid {field_name} '{value}'. Expected HH:MM (24-hour).")


def _json_default(obj: Any) -> Any:
    if isinstance(obj, (date, datetime, time)):
        return obj.isoformat()
    if isinstance(obj, Decimal):
        return float(obj)
    if isinstance(obj, Path):
        return str(obj)
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


def _serialize_batch(batch: Batch) -> dict[str, Any]:
    return {
        "id": batch.id,
        "name": batch.name,
        "start_time": batch.start_time.isoformat() if batch.start_time else None,
        "end_time": batch.end_time.isoformat() if batch.end_time else None,
        "days": batch.days,
        "monthly_fee": float(batch.monthly_fee) if batch.monthly_fee is not None else None,
        "active": bool(batch.active),
    }


def _serialize_student(student: Student) -> dict[str, Any]:
    parent = getattr(student, "parent", None)
    batch = getattr(student, "batch", None)
    return {
        "id": student.id,
        "admission_number": student.admission_number,
        "first_name": student.first_name,
        "last_name": student.last_name,
        "full_name": f"{student.first_name} {student.last_name}".strip()
        if student.last_name
        else student.first_name,
        "batch_id": student.batch_id,
        "batch_name": batch.name if batch else None,
        "status": student.status,
        "date_of_birth": student.date_of_birth.isoformat() if student.date_of_birth else None,
        "school_name": student.school_name,
        "admission_date": student.admission_date.isoformat() if student.admission_date else None,
        "monthly_fee": float(student.monthly_fee) if student.monthly_fee is not None else None,
        "notes": student.notes,
        "parent": {
            "id": parent.id,
            "name": parent.name,
            "phone": parent.phone,
            "whatsapp_number": parent.whatsapp_number,
        }
        if parent
        else None,
    }


def _serialize_fee(fee: Any) -> dict[str, Any]:
    student = getattr(fee, "student", None)
    batch = getattr(fee, "batch", None)
    return {
        "id": fee.id,
        "student_id": fee.student_id,
        "student_name": (
            f"{student.first_name} {student.last_name or ''}".strip()
            if student
            else None
        ),
        "batch_id": fee.batch_id,
        "batch_name": batch.name if batch else None,
        "academic_year": fee.academic_year,
        "fee_month": fee.fee_month,
        "amount_due": float(fee.amount_due),
        "discount": float(fee.discount),
        "final_amount_due": float(fee.final_amount_due),
        "total_paid": float(fee.total_paid),
        "outstanding_balance": float(fee.outstanding_balance),
        "due_date": fee.due_date.isoformat() if fee.due_date else None,
        "status": fee.status,
        "notes": fee.notes,
    }


def _resolve_batch(
    session: Session,
    *,
    batch_id: int | None = None,
    batch_name: str | None = None,
    create_if_missing: bool = False,
) -> Batch:
    if batch_id is not None:
        batch = batch_service.get_batch(session, int(batch_id))
        if batch is None:
            raise ValueError(f"Batch with ID {batch_id} does not exist.")
        return batch

    clean_name = (batch_name or "").strip()
    if not clean_name:
        raise ValueError("Either 'batch_id' or 'batch_name' must be provided.")

    existing = session.scalar(
        select(Batch).where(Batch.name.ilike(clean_name))
    )
    if existing is not None:
        return existing

    if not create_if_missing:
        raise ValueError(
            f"Batch '{clean_name}' does not exist. Call list_batches to see existing "
            f"batches, or set create_missing_batches=true."
        )
    return batch_service.create_batch(session, name=clean_name)


def _split_student_name(row: dict[str, Any]) -> tuple[str, str | None]:
    first_name = (row.get("first_name") or "").strip()
    last_name = (row.get("last_name") or "").strip() or None
    if first_name:
        return first_name, last_name

    full_name = (row.get("full_name") or row.get("name") or "").strip()
    if not full_name:
        raise ValueError("Student 'first_name' (or 'full_name'/'name') is required.")
    parts = full_name.split(None, 1)
    return parts[0], (parts[1].strip() if len(parts) > 1 else None)


# ---------------------------------------------------------------------------
# Tool Registry & Handlers
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _ToolDef:
    name: str
    description: str
    input_schema: dict[str, Any]
    handler: Callable[[Session, dict[str, Any]], Any]


TOOL_REGISTRY: dict[str, _ToolDef] = {}


def _register(
    name: str,
    description: str,
    input_schema: dict[str, Any],
) -> Callable[[Callable[[Session, dict[str, Any]], Any]], Callable[[Session, dict[str, Any]], Any]]:
    def decorator(
        fn: Callable[[Session, dict[str, Any]], Any],
    ) -> Callable[[Session, dict[str, Any]], Any]:
        TOOL_REGISTRY[name] = _ToolDef(
            name=name,
            description=description,
            input_schema=input_schema,
            handler=fn,
        )
        return fn

    return decorator


# --- Batch Tools ---


@_register(
    "list_batches",
    "List coaching batches in TAMS (active batches by default, or all including inactive).",
    {
        "type": "object",
        "properties": {
            "include_inactive": {
                "type": "boolean",
                "description": "Include deactivated batches as well (default false).",
                "default": False,
            }
        },
    },
)
def _tool_list_batches(session: Session, args: dict[str, Any]) -> dict[str, Any]:
    include_inactive = bool(args.get("include_inactive", False))
    stmt = select(Batch).order_by(Batch.name)
    if not include_inactive:
        stmt = stmt.where(Batch.active.is_(True))
    batches = list(session.scalars(stmt).all())
    return {"count": len(batches), "batches": [_serialize_batch(b) for b in batches]}


@_register(
    "create_batch",
    "Create a new coaching batch.",
    {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Unique batch name, e.g. 'Class 10 Science'."},
            "start_time": {"type": "string", "description": "Optional start time in HH:MM (24-hour)."},
            "end_time": {"type": "string", "description": "Optional end time in HH:MM (24-hour)."},
            "days": {"type": "string", "description": "Optional schedule days, e.g. 'Mon,Wed,Fri'."},
            "monthly_fee": {"type": "number", "description": "Optional default monthly fee."},
        },
        "required": ["name"],
    },
)
def _tool_create_batch(session: Session, args: dict[str, Any]) -> dict[str, Any]:
    batch = batch_service.create_batch(
        session,
        name=str(args["name"]),
        start_time=_parse_time(args.get("start_time"), "start_time"),
        end_time=_parse_time(args.get("end_time"), "end_time"),
        days=args.get("days"),
        monthly_fee=args.get("monthly_fee"),
    )
    return {"batch": _serialize_batch(batch)}


@_register(
    "update_batch",
    "Update an existing batch's name, timing, days, monthly_fee, or active status.",
    {
        "type": "object",
        "properties": {
            "batch_id": {"type": "integer", "description": "Batch ID to update."},
            "name": {"type": "string"},
            "start_time": {"type": "string", "description": "HH:MM (24-hour)."},
            "end_time": {"type": "string", "description": "HH:MM (24-hour)."},
            "days": {"type": "string"},
            "monthly_fee": {"type": "number"},
            "active": {"type": "boolean"},
        },
        "required": ["batch_id"],
    },
)
def _tool_update_batch(session: Session, args: dict[str, Any]) -> dict[str, Any]:
    kwargs: dict[str, Any] = {}
    for key in ("name", "days", "monthly_fee", "active"):
        if key in args and args[key] is not None:
            kwargs[key] = args[key]
    if args.get("start_time") is not None:
        kwargs["start_time"] = _parse_time(args["start_time"], "start_time")
    if args.get("end_time") is not None:
        kwargs["end_time"] = _parse_time(args["end_time"], "end_time")
    batch = batch_service.update_batch(session, int(args["batch_id"]), **kwargs)
    if batch is None:
        raise ValueError(f"Batch ID {args['batch_id']} not found.")
    return {"batch": _serialize_batch(batch)}


# --- Student Tools ---


@_register(
    "list_students",
    "Search or list students filtered by batch, status, or name/admission number.",
    {
        "type": "object",
        "properties": {
            "batch_id": {"type": "integer", "description": "Optional batch ID filter."},
            "status": {
                "type": "string",
                "description": "Status filter: ACTIVE, INACTIVE, ALUMNI, LEFT, or ALL (default ACTIVE).",
                "default": "ACTIVE",
            },
            "search": {
                "type": "string",
                "description": "Optional case-insensitive substring match on name, admission number, or parent phone.",
            },
            "limit": {"type": "integer", "description": "Max rows to return (default 200).", "default": 200},
        },
    },
)
def _tool_list_students(session: Session, args: dict[str, Any]) -> dict[str, Any]:
    batch_id = args.get("batch_id")
    status = str(args.get("status", "ACTIVE")).strip().upper()
    search = (args.get("search") or "").strip().lower()
    limit = max(1, min(int(args.get("limit", 200)), 1000))

    students = student_service.get_students_by_batch(
        session,
        batch_id=int(batch_id) if batch_id is not None else None,
        include_inactive=(status != "ACTIVE"),
    )
    if status not in ("ALL", "ACTIVE"):
        students = [s for s in students if s.status.upper() == status]
    if search:
        filtered = []
        for s in students:
            full = f"{s.first_name} {s.last_name or ''}".lower()
            adm = (s.admission_number or "").lower()
            phone = (s.parent.phone or "").lower() if s.parent else ""
            if search in full or search in adm or search in phone:
                filtered.append(s)
        students = filtered

    total = len(students)
    students = students[:limit]
    return {
        "total_matched": total,
        "returned": len(students),
        "students": [_serialize_student(s) for s in students],
    }


@_register(
    "get_student",
    "Get full details of a single student by student_id or admission_number.",
    {
        "type": "object",
        "properties": {
            "student_id": {"type": "integer"},
            "admission_number": {"type": "string"},
        },
    },
)
def _tool_get_student(session: Session, args: dict[str, Any]) -> dict[str, Any]:
    student: Student | None = None
    if args.get("student_id") is not None:
        student = student_service.get_student(session, int(args["student_id"]))
    elif args.get("admission_number"):
        adm = str(args["admission_number"]).strip()
        row = session.scalar(select(Student).where(Student.admission_number == adm))
        if row is not None:
            student = student_service.get_student(session, row.id)
    else:
        raise ValueError("Provide either 'student_id' or 'admission_number'.")

    if student is None:
        raise ValueError("Student not found.")
    return {"student": _serialize_student(student)}


def _create_single_student_record(
    session: Session,
    row: dict[str, Any],
    *,
    default_batch_id: int | None = None,
    default_batch_name: str | None = None,
    create_missing_batch: bool = False,
    auto_generate_admission_number: bool = True,
) -> Student:
    first_name, last_name = _split_student_name(row)
    batch = _resolve_batch(
        session,
        batch_id=row.get("batch_id", default_batch_id),
        batch_name=row.get("batch_name", default_batch_name),
        create_if_missing=create_missing_batch,
    )
    adm = (row.get("admission_number") or "").strip() or None
    if adm is None and auto_generate_admission_number:
        adm = student_service.generate_next_admission_number(session)

    parent_name = (row.get("parent_name") or "").strip() or f"Parent of {first_name}"
    parent_phone = (row.get("parent_phone") or row.get("phone") or "").strip() or None
    whatsapp = (row.get("whatsapp_number") or "").strip() or parent_phone
    dob = _parse_date(row.get("date_of_birth") or row.get("dob"), "date_of_birth")
    adm_date = _parse_date(row.get("admission_date"), "admission_date") or date.today()
    school_name = (row.get("school_name") or row.get("school") or "").strip() or None
    status = str(row.get("status") or "ACTIVE").strip().upper()
    notes = (row.get("notes") or "").strip() or None
    monthly_fee = float(row["monthly_fee"]) if row.get("monthly_fee") is not None else None

    return student_service.create_student_with_parent(
        session,
        admission_number=adm,
        first_name=first_name,
        last_name=last_name,
        parent_name=parent_name,
        parent_phone=parent_phone,
        whatsapp_number=whatsapp,
        batch_id=batch.id,
        date_of_birth=dob,
        school_name=school_name,
        admission_date=adm_date,
        status=status,
        notes=notes,
        monthly_fee=monthly_fee,
    )


@_register(
    "create_student",
    "Create a single student along with their parent record. Auto-generates admission_number if omitted.",
    {
        "type": "object",
        "properties": {
            "first_name": {"type": "string"},
            "last_name": {"type": "string"},
            "full_name": {"type": "string", "description": "Alternative to first_name/last_name."},
            "admission_number": {"type": "string", "description": "Optional; auto-generated if omitted."},
            "batch_id": {"type": "integer"},
            "batch_name": {"type": "string", "description": "Batch name if batch_id is not known."},
            "create_missing_batch": {"type": "boolean", "default": False},
            "parent_name": {"type": "string"},
            "parent_phone": {"type": "string"},
            "whatsapp_number": {"type": "string"},
            "date_of_birth": {"type": "string", "description": "YYYY-MM-DD"},
            "school_name": {"type": "string"},
            "admission_date": {"type": "string", "description": "YYYY-MM-DD (defaults to today)"},
            "monthly_fee": {"type": "number"},
            "status": {"type": "string", "default": "ACTIVE"},
            "notes": {"type": "string"},
        },
    },
)
def _tool_create_student(session: Session, args: dict[str, Any]) -> dict[str, Any]:
    student = _create_single_student_record(
        session,
        args,
        create_missing_batch=bool(args.get("create_missing_batch", False)),
    )
    return {"student": _serialize_student(student)}


_BULK_STUDENT_ITEM_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "first_name": {"type": "string"},
        "last_name": {"type": "string"},
        "full_name": {"type": "string", "description": "Used if first_name is not split."},
        "admission_number": {"type": "string"},
        "batch_id": {"type": "integer"},
        "batch_name": {"type": "string"},
        "parent_name": {"type": "string"},
        "parent_phone": {"type": "string"},
        "phone": {"type": "string", "description": "Alias for parent_phone."},
        "whatsapp_number": {"type": "string"},
        "date_of_birth": {"type": "string", "description": "YYYY-MM-DD"},
        "school_name": {"type": "string"},
        "admission_date": {"type": "string", "description": "YYYY-MM-DD"},
        "monthly_fee": {"type": "number"},
        "status": {"type": "string"},
        "notes": {"type": "string"},
    },
}


@_register(
    "bulk_create_students",
    (
        "Bulk-import multiple students (e.g. extracted from a photo of a student register "
        "or admission sheet). Isolates row errors so valid rows still succeed, optionally "
        "creates missing batches, auto-generates admission numbers, and supports dry_run."
    ),
    {
        "type": "object",
        "properties": {
            "students": {
                "type": "array",
                "items": _BULK_STUDENT_ITEM_SCHEMA,
                "description": "List of student objects extracted from the sheet.",
            },
            "default_batch_id": {
                "type": "integer",
                "description": "Fallback batch ID for rows that do not specify batch_id/batch_name.",
            },
            "default_batch_name": {
                "type": "string",
                "description": "Fallback batch name for rows that do not specify batch_id/batch_name.",
            },
            "create_missing_batches": {
                "type": "boolean",
                "description": "Automatically create batches referenced by batch_name if not found.",
                "default": False,
            },
            "auto_generate_admission_numbers": {
                "type": "boolean",
                "description": "Auto-generate admission numbers when omitted (default true).",
                "default": True,
            },
            "skip_duplicates": {
                "type": "boolean",
                "description": "Skip rows with duplicate admission_number instead of failing (default true).",
                "default": True,
            },
            "dry_run": {
                "type": "boolean",
                "description": "Validate and preview import without saving to database (default false).",
                "default": False,
            },
        },
        "required": ["students"],
    },
)
def _tool_bulk_create_students(session: Session, args: dict[str, Any]) -> dict[str, Any]:
    rows = args.get("students")
    if not isinstance(rows, list) or not rows:
        raise ValueError("'students' must be a non-empty array of student objects.")

    default_batch_id = args.get("default_batch_id")
    default_batch_name = args.get("default_batch_name")
    create_missing = bool(args.get("create_missing_batches", False))
    auto_adm = bool(args.get("auto_generate_admission_numbers", True))
    skip_dups = bool(args.get("skip_duplicates", True))
    dry_run = bool(args.get("dry_run", False))

    created: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    for idx, row in enumerate(rows):
        if not isinstance(row, dict):
            errors.append({"index": idx, "error": "Row must be an object."})
            continue
        try:
            adm = (row.get("admission_number") or "").strip() or None
            if adm and skip_dups:
                dup = session.scalar(select(Student).where(Student.admission_number == adm))
                if dup is not None:
                    skipped.append(
                        {
                            "index": idx,
                            "admission_number": adm,
                            "reason": f"Duplicate admission_number '{adm}' (existing student ID {dup.id}).",
                        }
                    )
                    continue

            if dry_run:
                first_name, last_name = _split_student_name(row)
                batch = _resolve_batch(
                    session,
                    batch_id=row.get("batch_id", default_batch_id),
                    batch_name=row.get("batch_name", default_batch_name),
                    create_if_missing=False,
                )
                created.append(
                    {
                        "index": idx,
                        "preview": True,
                        "first_name": first_name,
                        "last_name": last_name,
                        "admission_number": adm or "(auto-generated)",
                        "batch_id": batch.id,
                        "batch_name": batch.name,
                    }
                )
            else:
                student = _create_single_student_record(
                    session,
                    row,
                    default_batch_id=default_batch_id,
                    default_batch_name=default_batch_name,
                    create_missing_batch=create_missing,
                    auto_generate_admission_number=auto_adm,
                )
                created.append({"index": idx, "student": _serialize_student(student)})
        except Exception as exc:
            session.rollback()
            errors.append({"index": idx, "row": row, "error": str(exc)})

    return {
        "dry_run": dry_run,
        "summary": {
            "total": len(rows),
            "created": len(created),
            "skipped": len(skipped),
            "errors": len(errors),
        },
        "created": created,
        "skipped": skipped,
        "errors": errors,
    }


@_register(
    "update_student",
    "Update an existing student and their parent details.",
    {
        "type": "object",
        "properties": {
            "student_id": {"type": "integer"},
            "admission_number": {"type": "string"},
            "first_name": {"type": "string"},
            "last_name": {"type": "string"},
            "parent_name": {"type": "string"},
            "parent_phone": {"type": "string"},
            "whatsapp_number": {"type": "string"},
            "batch_id": {"type": "integer"},
            "date_of_birth": {"type": "string", "description": "YYYY-MM-DD"},
            "school_name": {"type": "string"},
            "admission_date": {"type": "string", "description": "YYYY-MM-DD"},
            "status": {"type": "string", "enum": ["ACTIVE", "INACTIVE", "ALUMNI", "LEFT"]},
            "monthly_fee": {"type": "number"},
            "notes": {"type": "string"},
        },
        "required": ["student_id"],
    },
)
def _tool_update_student(session: Session, args: dict[str, Any]) -> dict[str, Any]:
    student_id = int(args["student_id"])
    existing = student_service.get_student(session, student_id)
    if existing is None:
        raise ValueError(f"Student ID {student_id} not found.")

    parent = existing.parent
    updated = student_service.update_student_with_parent(
        session,
        student_id=student_id,
        admission_number=args.get("admission_number", existing.admission_number),
        first_name=args.get("first_name", existing.first_name),
        last_name=args.get("last_name", existing.last_name),
        parent_name=args.get("parent_name", parent.name if parent else f"Parent of {existing.first_name}"),
        parent_phone=args.get("parent_phone", parent.phone if parent else None),
        whatsapp_number=args.get("whatsapp_number", parent.whatsapp_number if parent else None),
        batch_id=int(args["batch_id"]) if args.get("batch_id") is not None else existing.batch_id,
        date_of_birth=(
            _parse_date(args["date_of_birth"], "date_of_birth")
            if "date_of_birth" in args
            else existing.date_of_birth
        ),
        school_name=args.get("school_name", existing.school_name),
        admission_date=(
            _parse_date(args["admission_date"], "admission_date")
            if "admission_date" in args
            else existing.admission_date
        ),
        status=args.get("status", existing.status),
        notes=args.get("notes", existing.notes),
        monthly_fee=args.get("monthly_fee", existing.monthly_fee),
    )
    return {"student": _serialize_student(updated)}


@_register(
    "bulk_update_students",
    "Bulk-update batch assignment and/or status for multiple student IDs in one transaction.",
    {
        "type": "object",
        "properties": {
            "student_ids": {"type": "array", "items": {"type": "integer"}},
            "new_batch_id": {"type": "integer"},
            "new_status": {"type": "string", "enum": ["ACTIVE", "INACTIVE", "ALUMNI", "LEFT"]},
        },
        "required": ["student_ids"],
    },
)
def _tool_bulk_update_students(session: Session, args: dict[str, Any]) -> dict[str, Any]:
    count = student_service.bulk_update_students(
        session,
        [int(x) for x in args["student_ids"]],
        new_batch_id=int(args["new_batch_id"]) if args.get("new_batch_id") is not None else None,
        new_status=args.get("new_status"),
    )
    return {"updated_count": count}


@_register(
    "archive_student",
    "Archive (mark INACTIVE) a student by student_id.",
    {
        "type": "object",
        "properties": {"student_id": {"type": "integer"}},
        "required": ["student_id"],
    },
)
def _tool_archive_student(session: Session, args: dict[str, Any]) -> dict[str, Any]:
    student = student_service.archive_student(session, int(args["student_id"]))
    if student is None:
        raise ValueError(f"Student ID {args['student_id']} not found.")
    return {"student": _serialize_student(student)}


# --- Fee & Payment Tools ---


@_register(
    "list_fees",
    "List fee obligations filtered by batch, student, academic year, month, or status.",
    {
        "type": "object",
        "properties": {
            "batch_id": {"type": "integer"},
            "student_id": {"type": "integer"},
            "academic_year": {"type": "string", "description": "e.g. '2026-27' or '2026'"},
            "fee_month": {"type": "integer", "description": "Month number 1-12"},
            "status": {"type": "string", "enum": ["PENDING", "PARTIALLY_PAID", "PAID", "OVERDUE"]},
            "limit": {"type": "integer", "default": 200},
        },
    },
)
def _tool_list_fees(session: Session, args: dict[str, Any]) -> dict[str, Any]:
    fees = fee_service.get_fees(
        session,
        batch_id=int(args["batch_id"]) if args.get("batch_id") is not None else None,
        student_id=int(args["student_id"]) if args.get("student_id") is not None else None,
        academic_year=args.get("academic_year"),
        fee_month=int(args["fee_month"]) if args.get("fee_month") is not None else None,
        status=args.get("status"),
    )
    limit = max(1, min(int(args.get("limit", 200)), 1000))
    return {
        "total_matched": len(fees),
        "fees": [_serialize_fee(f) for f in fees[:limit]],
    }


@_register(
    "get_fees_summary",
    "Get aggregated fee totals (due, collected, pending, overdue) for optional batch/year/month.",
    {
        "type": "object",
        "properties": {
            "batch_id": {"type": "integer"},
            "academic_year": {"type": "string"},
            "fee_month": {"type": "integer"},
        },
    },
)
def _tool_get_fees_summary(session: Session, args: dict[str, Any]) -> dict[str, Any]:
    return fee_service.get_fees_summary(
        session,
        batch_id=int(args["batch_id"]) if args.get("batch_id") is not None else None,
        academic_year=args.get("academic_year"),
        fee_month=int(args["fee_month"]) if args.get("fee_month") is not None else None,
    )


@_register(
    "create_fee",
    "Create a fee obligation for a student.",
    {
        "type": "object",
        "properties": {
            "student_id": {"type": "integer"},
            "batch_id": {"type": "integer"},
            "academic_year": {"type": "string"},
            "fee_month": {"type": "integer"},
            "amount_due": {"type": "number"},
            "discount": {"type": "number", "default": 0},
            "due_date": {"type": "string", "description": "YYYY-MM-DD"},
            "notes": {"type": "string"},
        },
        "required": ["student_id", "batch_id", "academic_year", "fee_month", "amount_due"],
    },
)
def _tool_create_fee(session: Session, args: dict[str, Any]) -> dict[str, Any]:
    fee = fee_service.create_fee(
        session,
        student_id=int(args["student_id"]),
        batch_id=int(args["batch_id"]),
        academic_year=str(args["academic_year"]),
        fee_month=int(args["fee_month"]),
        amount_due=float(args["amount_due"]),
        discount=float(args.get("discount", 0)),
        due_date=_parse_date(args.get("due_date"), "due_date"),
        notes=args.get("notes"),
    )
    return {"fee": _serialize_fee(fee)}


@_register(
    "generate_monthly_fees",
    "Generate monthly fee obligations for all active students in a batch.",
    {
        "type": "object",
        "properties": {
            "batch_id": {"type": "integer"},
            "academic_year": {"type": "string"},
            "fee_month": {"type": "integer"},
            "due_date": {"type": "string", "description": "YYYY-MM-DD"},
        },
        "required": ["batch_id", "academic_year", "fee_month"],
    },
)
def _tool_generate_monthly_fees(session: Session, args: dict[str, Any]) -> dict[str, Any]:
    result = fee_service.generate_monthly_fees(
        session,
        batch_id=int(args["batch_id"]),
        academic_year=str(args["academic_year"]),
        fee_month=int(args["fee_month"]),
        due_date=_parse_date(args.get("due_date"), "due_date"),
    )
    return {"result": result}


@_register(
    "record_fee_payment",
    "Record a payment against a fee obligation.",
    {
        "type": "object",
        "properties": {
            "fee_id": {"type": "integer"},
            "amount": {"type": "number"},
            "payment_date": {"type": "string", "description": "YYYY-MM-DD (defaults to today)"},
            "payment_method": {"type": "string", "default": "Cash"},
            "receipt_number": {"type": "string"},
            "notes": {"type": "string"},
        },
        "required": ["fee_id", "amount"],
    },
)
def _tool_record_fee_payment(session: Session, args: dict[str, Any]) -> dict[str, Any]:
    payment = fee_service.record_payment(
        session,
        fee_id=int(args["fee_id"]),
        amount=float(args["amount"]),
        payment_date=_parse_date(args.get("payment_date"), "payment_date") or date.today(),
        payment_method=str(args.get("payment_method", "Cash")),
        receipt_number=args.get("receipt_number"),
        notes=args.get("notes"),
    )
    return {
        "payment": {
            "id": payment.id,
            "fee_id": payment.fee_id,
            "amount": float(payment.amount),
            "payment_date": payment.payment_date.isoformat(),
            "payment_method": payment.payment_method,
            "receipt_number": payment.receipt_number,
        }
    }


@_register(
    "bulk_record_fee_payments",
    "Record multiple fee payments in bulk with per-row error isolation.",
    {
        "type": "object",
        "properties": {
            "payments": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "fee_id": {"type": "integer"},
                        "amount": {"type": "number"},
                        "payment_date": {"type": "string"},
                        "payment_method": {"type": "string"},
                        "receipt_number": {"type": "string"},
                        "notes": {"type": "string"},
                    },
                    "required": ["fee_id", "amount"],
                },
            }
        },
        "required": ["payments"],
    },
)
def _tool_bulk_record_fee_payments(session: Session, args: dict[str, Any]) -> dict[str, Any]:
    items = args.get("payments") or []
    recorded: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for idx, item in enumerate(items):
        try:
            res = _tool_record_fee_payment(session, item)
            recorded.append({"index": idx, **res["payment"]})
        except Exception as exc:
            session.rollback()
            errors.append({"index": idx, "item": item, "error": str(exc)})
    return {
        "summary": {"total": len(items), "recorded": len(recorded), "errors": len(errors)},
        "recorded": recorded,
        "errors": errors,
    }


# --- Attendance Tools ---


@_register(
    "save_batch_attendance",
    "Save or update attendance for a batch on a given date (supports bulk student attendance).",
    {
        "type": "object",
        "properties": {
            "batch_id": {"type": "integer"},
            "attendance_date": {"type": "string", "description": "YYYY-MM-DD (defaults to today)"},
            "records": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "student_id": {"type": "integer"},
                        "status": {"type": "string", "enum": ["PRESENT", "ABSENT", "LATE", "EXCUSED"]},
                    },
                    "required": ["student_id", "status"],
                },
            },
        },
        "required": ["batch_id", "records"],
    },
)
def _tool_save_batch_attendance(session: Session, args: dict[str, Any]) -> dict[str, Any]:
    att_date = _parse_date(args.get("attendance_date"), "attendance_date") or date.today()
    mapping = {
        int(item["student_id"]): str(item["status"]).strip().upper()
        for item in args["records"]
    }
    saved = attendance_service.save_batch_attendance(
        session,
        batch_id=int(args["batch_id"]),
        attendance_date=att_date,
        attendance_records=mapping,
    )
    return {"saved_count": saved, "attendance_date": att_date.isoformat()}


@_register(
    "get_attendance_by_date",
    "Get attendance records for a batch on a specific date.",
    {
        "type": "object",
        "properties": {
            "batch_id": {"type": "integer"},
            "attendance_date": {"type": "string", "description": "YYYY-MM-DD"},
        },
        "required": ["batch_id", "attendance_date"],
    },
)
def _tool_get_attendance_by_date(session: Session, args: dict[str, Any]) -> dict[str, Any]:
    att_date = _parse_date(args["attendance_date"], "attendance_date")
    rows = attendance_service.get_attendance_by_date(
        session,
        batch_id=int(args["batch_id"]),
        attendance_date=att_date,
    )
    return {
        "attendance_date": att_date.isoformat(),
        "count": len(rows),
        "records": [
            {
                "id": r.id,
                "student_id": r.student_id,
                "batch_id": r.batch_id,
                "status": r.status,
            }
            for r in rows
        ],
    }


@_register(
    "get_student_attendance_summary",
    "Get attendance counts and percentage for a student.",
    {
        "type": "object",
        "properties": {"student_id": {"type": "integer"}},
        "required": ["student_id"],
    },
)
def _tool_get_student_attendance_summary(session: Session, args: dict[str, Any]) -> dict[str, Any]:
    return attendance_service.get_student_attendance_summary(session, int(args["student_id"]))


# --- Test & Results Tools ---


@_register(
    "list_tests",
    "List tests for a batch or across all batches.",
    {
        "type": "object",
        "properties": {
            "batch_id": {"type": "integer"},
            "upcoming_only": {"type": "boolean", "default": False},
        },
    },
)
def _tool_list_tests(session: Session, args: dict[str, Any]) -> dict[str, Any]:
    batch_id = int(args["batch_id"]) if args.get("batch_id") is not None else None
    if args.get("upcoming_only"):
        tests = test_service.get_upcoming_tests(session, batch_id=batch_id)
    else:
        tests = test_service.get_tests(session, batch_id=batch_id)
    return {
        "count": len(tests),
        "tests": [
            {
                "id": t.id,
                "batch_id": t.batch_id,
                "name": t.name,
                "test_date": t.test_date.isoformat() if t.test_date else None,
                "max_marks": float(t.max_marks),
            }
            for t in tests
        ],
    }


@_register(
    "create_test",
    "Create a new test for a batch.",
    {
        "type": "object",
        "properties": {
            "batch_id": {"type": "integer"},
            "name": {"type": "string"},
            "test_date": {"type": "string", "description": "YYYY-MM-DD"},
            "max_marks": {"type": "number"},
        },
        "required": ["batch_id", "name", "test_date", "max_marks"],
    },
)
def _tool_create_test(session: Session, args: dict[str, Any]) -> dict[str, Any]:
    t = test_service.create_test(
        session,
        batch_id=int(args["batch_id"]),
        name=str(args["name"]),
        test_date=_parse_date(args["test_date"], "test_date"),
        max_marks=float(args["max_marks"]),
    )
    return {
        "test": {
            "id": t.id,
            "batch_id": t.batch_id,
            "name": t.name,
            "test_date": t.test_date.isoformat(),
            "max_marks": float(t.max_marks),
        }
    }


@_register(
    "save_test_results",
    "Save or update bulk student marks for a test.",
    {
        "type": "object",
        "properties": {
            "test_id": {"type": "integer"},
            "entries": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "student_id": {"type": "integer"},
                        "marks": {"type": "number"},
                        "is_absent": {"type": "boolean", "default": False},
                        "remarks": {"type": "string"},
                    },
                    "required": ["student_id"],
                },
            },
        },
        "required": ["test_id", "entries"],
    },
)
def _tool_save_test_results(session: Session, args: dict[str, Any]) -> dict[str, Any]:
    saved = test_service.save_test_results(
        session,
        test_id=int(args["test_id"]),
        entries=list(args["entries"]),
    )
    return {"saved_count": saved, "test_id": int(args["test_id"])}


@_register(
    "get_test_results",
    "Get all recorded results for a test.",
    {
        "type": "object",
        "properties": {"test_id": {"type": "integer"}},
        "required": ["test_id"],
    },
)
def _tool_get_test_results(session: Session, args: dict[str, Any]) -> dict[str, Any]:
    rows = test_service.get_test_results(session, test_id=int(args["test_id"]))
    return {
        "count": len(rows),
        "results": [
            {
                "id": r.id,
                "student_id": r.student_id,
                "marks": float(r.marks),
                "is_absent": bool(r.is_absent),
                "remarks": r.remarks,
            }
            for r in rows
        ],
    }


# --- Lessons & Homework Tools ---


@_register(
    "list_lessons",
    "List lessons optionally filtered by batch_id and status.",
    {
        "type": "object",
        "properties": {
            "batch_id": {"type": "integer"},
            "status": {"type": "string"},
        },
    },
)
def _tool_list_lessons(session: Session, args: dict[str, Any]) -> dict[str, Any]:
    lessons = lesson_service.get_lessons(
        session,
        batch_id=int(args["batch_id"]) if args.get("batch_id") is not None else None,
        status=args.get("status"),
    )
    return {
        "count": len(lessons),
        "lessons": [
            {
                "id": l.id,
                "batch_id": l.batch_id,
                "title": l.title,
                "chapter": l.chapter,
                "topic": l.topic,
                "planned_date": l.planned_date.isoformat() if l.planned_date else None,
                "status": l.status,
            }
            for l in lessons
        ],
    }


@_register(
    "create_lesson",
    "Create a planned lesson for a batch.",
    {
        "type": "object",
        "properties": {
            "batch_id": {"type": "integer"},
            "title": {"type": "string"},
            "planned_date": {"type": "string", "description": "YYYY-MM-DD"},
            "chapter": {"type": "string"},
            "topic": {"type": "string"},
            "description": {"type": "string"},
            "duration_minutes": {"type": "integer"},
            "notes": {"type": "string"},
        },
        "required": ["batch_id", "title", "planned_date"],
    },
)
def _tool_create_lesson(session: Session, args: dict[str, Any]) -> dict[str, Any]:
    l = lesson_service.create_lesson(
        session,
        batch_id=int(args["batch_id"]),
        title=str(args["title"]),
        planned_date=_parse_date(args["planned_date"], "planned_date"),
        chapter=args.get("chapter"),
        topic=args.get("topic"),
        description=args.get("description"),
        duration_minutes=args.get("duration_minutes"),
        notes=args.get("notes"),
    )
    return {
        "lesson": {
            "id": l.id,
            "batch_id": l.batch_id,
            "title": l.title,
            "planned_date": l.planned_date.isoformat(),
            "status": l.status,
        }
    }


@_register(
    "mark_lesson_completed",
    "Mark a lesson as COMPLETED.",
    {
        "type": "object",
        "properties": {"lesson_id": {"type": "integer"}},
        "required": ["lesson_id"],
    },
)
def _tool_mark_lesson_completed(session: Session, args: dict[str, Any]) -> dict[str, Any]:
    l = lesson_service.mark_lesson_completed(session, int(args["lesson_id"]))
    return {"lesson_id": l.id, "status": l.status}


@_register(
    "list_homeworks",
    "List homework assignments optionally filtered by batch_id.",
    {
        "type": "object",
        "properties": {"batch_id": {"type": "integer"}},
    },
)
def _tool_list_homeworks(session: Session, args: dict[str, Any]) -> dict[str, Any]:
    hws = lesson_service.get_homeworks(
        session,
        batch_id=int(args["batch_id"]) if args.get("batch_id") is not None else None,
    )
    return {
        "count": len(hws),
        "homeworks": [
            {
                "id": h.id,
                "batch_id": h.batch_id,
                "title": h.title,
                "assigned_date": h.assigned_date.isoformat() if h.assigned_date else None,
                "due_date": h.due_date.isoformat() if h.due_date else None,
                "description": h.description,
            }
            for h in hws
        ],
    }


@_register(
    "create_homework",
    "Create a homework assignment for a batch.",
    {
        "type": "object",
        "properties": {
            "batch_id": {"type": "integer"},
            "title": {"type": "string"},
            "assigned_date": {"type": "string", "description": "YYYY-MM-DD (defaults to today)"},
            "due_date": {"type": "string", "description": "YYYY-MM-DD"},
            "description": {"type": "string"},
            "notes": {"type": "string"},
            "lesson_id": {"type": "integer"},
        },
        "required": ["batch_id", "title"],
    },
)
def _tool_create_homework(session: Session, args: dict[str, Any]) -> dict[str, Any]:
    hw = lesson_service.create_homework(
        session,
        batch_id=int(args["batch_id"]),
        title=str(args["title"]),
        assigned_date=_parse_date(args.get("assigned_date"), "assigned_date") or date.today(),
        due_date=_parse_date(args.get("due_date"), "due_date"),
        description=args.get("description"),
        notes=args.get("notes"),
        lesson_id=int(args["lesson_id"]) if args.get("lesson_id") is not None else None,
    )
    return {
        "homework": {
            "id": hw.id,
            "batch_id": hw.batch_id,
            "title": hw.title,
            "assigned_date": hw.assigned_date.isoformat(),
            "due_date": hw.due_date.isoformat() if hw.due_date else None,
        }
    }


# --- Expense Tools ---


@_register(
    "list_expenses",
    "List expenses filtered by category, status, or date range.",
    {
        "type": "object",
        "properties": {
            "category": {"type": "string"},
            "status": {"type": "string"},
            "start_date": {"type": "string", "description": "YYYY-MM-DD"},
            "end_date": {"type": "string", "description": "YYYY-MM-DD"},
        },
    },
)
def _tool_list_expenses(session: Session, args: dict[str, Any]) -> dict[str, Any]:
    expenses = expense_service.get_expenses(
        session,
        category=args.get("category"),
        status=args.get("status"),
        start_date=_parse_date(args.get("start_date"), "start_date"),
        end_date=_parse_date(args.get("end_date"), "end_date"),
    )
    return {
        "count": len(expenses),
        "expenses": [
            {
                "id": e.id,
                "description": e.description,
                "category": e.category,
                "amount": float(e.amount),
                "expense_date": e.expense_date.isoformat() if e.expense_date else None,
                "payee": e.payee,
                "status": e.status,
            }
            for e in expenses
        ],
    }


@_register(
    "get_expenses_summary",
    "Get expense summary totals for an optional date range.",
    {
        "type": "object",
        "properties": {
            "start_date": {"type": "string", "description": "YYYY-MM-DD"},
            "end_date": {"type": "string", "description": "YYYY-MM-DD"},
        },
    },
)
def _tool_get_expenses_summary(session: Session, args: dict[str, Any]) -> dict[str, Any]:
    return expense_service.get_expenses_summary(
        session,
        start_date=_parse_date(args.get("start_date"), "start_date"),
        end_date=_parse_date(args.get("end_date"), "end_date"),
    )


@_register(
    "create_expense",
    "Create an expense record (optionally marking it paid immediately).",
    {
        "type": "object",
        "properties": {
            "description": {"type": "string"},
            "category": {"type": "string"},
            "amount": {"type": "number"},
            "expense_date": {"type": "string", "description": "YYYY-MM-DD (defaults to today)"},
            "payee": {"type": "string"},
            "due_date": {"type": "string", "description": "YYYY-MM-DD"},
            "notes": {"type": "string"},
            "paid_immediately": {"type": "boolean", "default": False},
            "payment_method": {"type": "string", "default": "Cash"},
        },
        "required": ["description", "category", "amount"],
    },
)
def _tool_create_expense(session: Session, args: dict[str, Any]) -> dict[str, Any]:
    exp_date = _parse_date(args.get("expense_date"), "expense_date") or date.today()
    init_pay = None
    if args.get("paid_immediately"):
        init_pay = {
            "amount": float(args["amount"]),
            "payment_date": exp_date,
            "payment_method": args.get("payment_method", "Cash"),
        }
    exp = expense_service.create_expense(
        session,
        description=str(args["description"]),
        category=str(args["category"]),
        amount=float(args["amount"]),
        expense_date=exp_date,
        payee=args.get("payee"),
        due_date=_parse_date(args.get("due_date"), "due_date"),
        notes=args.get("notes"),
        initial_payment=init_pay,
    )
    return {
        "expense": {
            "id": exp.id,
            "description": exp.description,
            "category": exp.category,
            "amount": float(exp.amount),
            "expense_date": exp.expense_date.isoformat(),
            "status": exp.status,
        }
    }


@_register(
    "record_expense_payment",
    "Record a payment against an existing expense.",
    {
        "type": "object",
        "properties": {
            "expense_id": {"type": "integer"},
            "amount": {"type": "number"},
            "payment_date": {"type": "string", "description": "YYYY-MM-DD (defaults to today)"},
            "payment_method": {"type": "string", "default": "Cash"},
            "reference_number": {"type": "string"},
            "notes": {"type": "string"},
        },
        "required": ["expense_id", "amount"],
    },
)
def _tool_record_expense_payment(session: Session, args: dict[str, Any]) -> dict[str, Any]:
    pay = expense_service.record_expense_payment(
        session,
        expense_id=int(args["expense_id"]),
        amount=float(args["amount"]),
        payment_date=_parse_date(args.get("payment_date"), "payment_date") or date.today(),
        payment_method=str(args.get("payment_method", "Cash")),
        reference_number=args.get("reference_number"),
        notes=args.get("notes"),
    )
    return {
        "payment": {
            "id": pay.id,
            "expense_id": pay.expense_id,
            "amount": float(pay.amount),
            "payment_date": pay.payment_date.isoformat(),
        }
    }


# --- Analytics, Dashboard & Backup Tools ---


@_register(
    "get_dashboard_overview",
    "Get coaching center overview KPIs, alerts, and active batch counts.",
    {"type": "object", "properties": {}},
)
def _tool_get_dashboard_overview(session: Session, args: dict[str, Any]) -> dict[str, Any]:
    alerts = dashboard_service.get_dashboard_alerts(session)
    overview = analytics_service.get_coaching_overview(session)
    batches = batch_service.get_active_batches(session)
    return {
        "overview": overview,
        "alerts": alerts,
        "active_batches": [_serialize_batch(b) for b in batches],
    }


@_register(
    "get_student_risk_analysis",
    "Identify at-risk students based on attendance and test performance.",
    {
        "type": "object",
        "properties": {"batch_id": {"type": "integer"}},
    },
)
def _tool_get_student_risk_analysis(session: Session, args: dict[str, Any]) -> dict[str, Any]:
    batch_id = int(args["batch_id"]) if args.get("batch_id") is not None else None
    return {"at_risk": analytics_service.get_student_risk_analysis(session, batch_id=batch_id)}


@_register(
    "create_database_backup",
    "Create a verified backup of the TAMS SQLite database.",
    {
        "type": "object",
        "properties": {"label": {"type": "string", "description": "Optional label for the backup."}},
    },
)
def _tool_create_database_backup(session: Session, args: dict[str, Any]) -> dict[str, Any]:
    return backup_service.create_database_backup(custom_label=args.get("label"))


@_register(
    "list_database_backups",
    "List available TAMS database backups.",
    {"type": "object", "properties": {}},
)
def _tool_list_database_backups(session: Session, args: dict[str, Any]) -> dict[str, Any]:
    return {"backups": backup_service.list_backups()}


# ---------------------------------------------------------------------------
# MCP Resources & Prompts
# ---------------------------------------------------------------------------

_STUDENT_IMPORT_GUIDE = """# TAMS Bulk Student Import Guide (for AI Agents)

When a teacher uploads a photo of a student register, admission sheet, or spreadsheet:
1. Call `list_batches` first to see existing batch IDs and names.
2. Extract every student row from the photo carefully:
   - `first_name`, `last_name` (or `full_name`)
   - `admission_number` (if shown; otherwise omit so TAMS auto-generates ADM-XXXX)
   - `batch_name` or `batch_id` (if all students belong to one batch, pass `default_batch_id` or `default_batch_name`)
   - `parent_name`, `parent_phone`, `whatsapp_number`
   - `school_name`, `date_of_birth` (YYYY-MM-DD), `admission_date` (YYYY-MM-DD), `monthly_fee`, `notes`
3. Call `bulk_create_students` with `dry_run=true` if you want to validate first, or directly with `create_missing_batches=true` if the teacher asked to create new batches.
4. Report the exact counts (`created`, `skipped`, `errors`) and any row-level issues back to the teacher.
"""


def list_resources() -> list[dict[str, Any]]:
    return [
        {
            "uri": "tams://overview",
            "name": "Coaching Center Overview",
            "description": "Live TAMS overview metrics, alerts, and active batches.",
            "mimeType": "application/json",
        },
        {
            "uri": "tams://batches",
            "name": "Active Batches",
            "description": "List of active batches with IDs, schedules, and default monthly fees.",
            "mimeType": "application/json",
        },
        {
            "uri": "tams://students",
            "name": "Active Students Directory",
            "description": "List of active students and parent contact information.",
            "mimeType": "application/json",
        },
        {
            "uri": "tams://schema/student-import",
            "name": "Student Photo Import Guide",
            "description": "Instructions for extracting student sheet photos into bulk_create_students.",
            "mimeType": "text/markdown",
        },
    ]


def read_resource(uri: str) -> dict[str, Any]:
    if uri == "tams://schema/student-import":
        return {"contents": [{"uri": uri, "mimeType": "text/markdown", "text": _STUDENT_IMPORT_GUIDE}]}

    with SessionLocal() as session:
        if uri == "tams://overview":
            payload = _tool_get_dashboard_overview(session, {})
        elif uri == "tams://batches":
            payload = _tool_list_batches(session, {"include_inactive": False})
        elif uri == "tams://students":
            payload = _tool_list_students(session, {"status": "ACTIVE", "limit": 500})
        else:
            raise ValueError(f"Unknown resource URI: {uri}")

    return {
        "contents": [
            {
                "uri": uri,
                "mimeType": "application/json",
                "text": json.dumps(payload, default=_json_default, indent=2),
            }
        ]
    }


def list_prompts() -> list[dict[str, Any]]:
    return [
        {
            "name": "import_students_from_photo",
            "description": "Extract students from an uploaded sheet/register photo and bulk-add them into TAMS.",
            "arguments": [
                {
                    "name": "batch_name",
                    "description": "Optional target batch name if all students belong to one batch.",
                    "required": False,
                }
            ],
        },
        {
            "name": "bulk_mark_attendance_from_sheet",
            "description": "Extract attendance from a register photo and save it via save_batch_attendance.",
            "arguments": [
                {"name": "batch_name", "description": "Target batch name.", "required": False},
                {"name": "attendance_date", "description": "Date in YYYY-MM-DD.", "required": False},
            ],
        },
    ]


def get_prompt(name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    arguments = arguments or {}
    if name == "import_students_from_photo":
        batch_hint = (
            f" Target batch: {arguments['batch_name']}."
            if arguments.get("batch_name")
            else ""
        )
        return {
            "description": "Import students from a photo of a student data sheet into TAMS.",
            "messages": [
                {
                    "role": "user",
                    "content": {
                        "type": "text",
                        "text": (
                            "Extract all student rows from the attached sheet image and add them to TAMS."
                            f"{batch_hint}\n\n{_STUDENT_IMPORT_GUIDE}"
                        ),
                    },
                }
            ],
        }
    if name == "bulk_mark_attendance_from_sheet":
        return {
            "description": "Mark batch attendance from an uploaded attendance sheet photo.",
            "messages": [
                {
                    "role": "user",
                    "content": {
                        "type": "text",
                        "text": (
                            "1. Call `list_batches` and `list_students` to match student names/admission "
                            "numbers to `student_id`.\n"
                            "2. Map each student's mark to PRESENT, ABSENT, LATE, or EXCUSED.\n"
                            "3. Call `save_batch_attendance` with `batch_id`, `attendance_date`, and `records`."
                        ),
                    },
                }
            ],
        }
    raise ValueError(f"Unknown prompt: {name}")


# ---------------------------------------------------------------------------
# JSON-RPC 2.0 MCP Server Dispatcher
# ---------------------------------------------------------------------------


class TAMSMCPServer:
    """Stateless JSON-RPC 2.0 MCP protocol handler backed by TAMS services."""

    def __init__(self, ensure_db: bool = True) -> None:
        self._db_initialized = not ensure_db

    def _ensure_database(self) -> None:
        if not self._db_initialized:
            with contextlib.redirect_stdout(sys.stderr):
                init_database()
            self._db_initialized = True

    def list_tools(self) -> list[dict[str, Any]]:
        return [
            {
                "name": tool.name,
                "description": tool.description,
                "inputSchema": tool.input_schema,
            }
            for tool in TOOL_REGISTRY.values()
        ]

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        tool = TOOL_REGISTRY.get(name)
        if tool is None:
            return {
                "content": [{"type": "text", "text": f"Unknown tool: '{name}'"}],
                "isError": True,
            }

        self._ensure_database()
        args = arguments or {}
        with contextlib.redirect_stdout(sys.stderr):
            with SessionLocal() as session:
                try:
                    result = tool.handler(session, args)
                    return {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(result, default=_json_default, indent=2),
                            }
                        ],
                        "isError": False,
                    }
                except Exception as exc:
                    session.rollback()
                    logger.warning("Tool '%s' failed: %s", name, exc)
                    return {
                        "content": [{"type": "text", "text": f"Error: {exc}"}],
                        "isError": True,
                    }

    def handle_message(self, request: dict[str, Any]) -> dict[str, Any] | None:
        """
        Process a single JSON-RPC 2.0 request or notification.
        Returns a response dict, or None for notifications.
        """
        req_id = request.get("id")
        method = request.get("method", "")
        params = request.get("params") or {}

        # Notifications have no 'id' and must not receive a response
        if req_id is None and method.startswith("notifications/"):
            return None

        try:
            if method == "initialize":
                requested_ver = params.get("protocolVersion")
                protocol_ver = (
                    requested_ver
                    if requested_ver in SUPPORTED_PROTOCOL_VERSIONS
                    else DEFAULT_PROTOCOL_VERSION
                )
                result = {
                    "protocolVersion": protocol_ver,
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "resources": {"subscribe": False, "listChanged": False},
                        "prompts": {"listChanged": False},
                    },
                    "serverInfo": {
                        "name": "tams-mcp",
                        "title": "TAMS Coaching Management MCP Server",
                        "version": __version__,
                    },
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": self.list_tools()}
            elif method == "tools/call":
                result = self.call_tool(
                    str(params.get("name", "")),
                    params.get("arguments") or {},
                )
            elif method == "resources/list":
                result = {"resources": list_resources()}
            elif method == "resources/read":
                self._ensure_database()
                result = read_resource(str(params.get("uri", "")))
            elif method == "prompts/list":
                result = {"prompts": list_prompts()}
            elif method == "prompts/get":
                result = get_prompt(
                    str(params.get("name", "")),
                    params.get("arguments") or {},
                )
            else:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Method not found: {method}"},
                }

            if req_id is None:
                return None
            return {"jsonrpc": "2.0", "id": req_id, "result": result}
        except Exception as exc:
            logger.exception("Error handling MCP method '%s'", method)
            if req_id is None:
                return None
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": str(exc)},
            }

    def run_stdio(
        self,
        stdin: Any | None = None,
        stdout: Any | None = None,
    ) -> None:
        """Run the newline-delimited JSON-RPC 2.0 stdio loop."""
        configure_mcp_logging()
        in_stream = stdin or sys.stdin
        out_stream = stdout or sys.stdout
        logger.info("TAMS MCP stdio server v%s started.", __version__)

        for raw_line in in_stream:
            line = raw_line.strip()
            if not line:
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError as exc:
                err_resp = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {exc}"},
                }
                out_stream.write(json.dumps(err_resp) + "\n")
                out_stream.flush()
                continue

            response = self.handle_message(payload)
            if response is not None:
                out_stream.write(json.dumps(response, default=_json_default) + "\n")
                out_stream.flush()


def run_mcp_stdio() -> None:
    """Entry point for running the TAMS MCP server over stdio."""
    server = TAMSMCPServer(ensure_db=True)
    server.run_stdio()
