"""Sync wire schemas, UTC normalization, entity registry, and atomic SQLite snapshot utilities."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
import json
import os
from pathlib import Path
import sqlite3
from typing import Any, Literal, Optional
import uuid

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from src.infrastructure.db.models import (
    Assignment,
    Course,
    ExamSettings,
    Examination,
    GradeScale,
    Semester,
    Subject,
    SubjectPrerequisite,
    SubjectRule,
    SyncFieldsMixin,
    University,
    UserCourse,
    utcnow,
)


class SyncError(Exception):
    """Base error raised by sync serialization or apply logic."""


class UnknownEntityTypeError(SyncError):
    """Raised when an unknown entity_type is referenced."""


class MissingParentError(SyncError):
    """Raised when a payload references a parent *_sync_id that does not exist."""


def ensure_utc(dt: datetime) -> datetime:
    """Normalize a datetime to timezone-aware UTC.

    Naive datetimes are assumed to already represent UTC (SQLite strips tzinfo
    on readback). Aware datetimes in any offset are converted to UTC.
    """
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_utc(value: datetime | str) -> datetime:
    """Parse an ISO-8601 string or datetime and normalize it to UTC."""
    if isinstance(value, datetime):
        return ensure_utc(value)
    if isinstance(value, str):
        raw = value.strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        return ensure_utc(datetime.fromisoformat(raw))
    raise TypeError(f"Expected datetime or ISO-8601 string, got {type(value).__name__}")


@dataclass(frozen=True)
class EntitySpec:
    """Declarative sync metadata for a synchronized ORM table."""

    entity_type: str
    model: type[SyncFieldsMixin]
    scalar_fields: tuple[str, ...]
    fk_fields: dict[str, tuple[str, str]]  # local_fk_col -> (payload_sync_key, parent_entity_type)
    natural_key_fields: tuple[str, ...] = ()
    required_fks: tuple[str, ...] = ()
    cascade_children: tuple[tuple[str, str], ...] = ()  # (child_entity_type, child_fk_col)


# Topological dependency order: parents before children
SYNC_ENTITY_ORDER: tuple[str, ...] = (
    "university",
    "grade_scales",
    "courses",
    "user_courses",
    "semesters",
    "subjects",
    "subject_prerequisite",
    "assignments",
    "examinations",
    "exam_settings",
    "subject_rules",
)

ENTITY_SPECS: dict[str, EntitySpec] = {
    "university": EntitySpec(
        entity_type="university",
        model=University,
        scalar_fields=("name",),
        fk_fields={},
        natural_key_fields=("name",),
    ),
    "grade_scales": EntitySpec(
        entity_type="grade_scales",
        model=GradeScale,
        scalar_fields=("scale_name", "grade", "label", "min_mark", "gpa_point", "band_type"),
        fk_fields={},
        natural_key_fields=("scale_name", "grade", "band_type"),
    ),
    "courses": EntitySpec(
        entity_type="courses",
        model=Course,
        scalar_fields=("name", "code", "gpa_scale"),
        fk_fields={
            "grading_scale_id": ("grading_scale_sync_id", "grade_scales"),
            "university_id": ("university_sync_id", "university"),
        },
        natural_key_fields=("code",),
        required_fks=("grading_scale_id",),
        cascade_children=(
            ("user_courses", "course_id"),
            ("semesters", "course_id"),
        ),
    ),
    "user_courses": EntitySpec(
        entity_type="user_courses",
        model=UserCourse,
        scalar_fields=("user_id", "is_default"),
        fk_fields={
            "course_id": ("course_sync_id", "courses"),
        },
        natural_key_fields=("user_id", "course_id"),
        required_fks=("course_id",),
    ),
    "semesters": EntitySpec(
        entity_type="semesters",
        model=Semester,
        scalar_fields=("name", "year"),
        fk_fields={
            "course_id": ("course_sync_id", "courses"),
        },
        natural_key_fields=("course_id", "name", "year"),
        cascade_children=(("subjects", "semester_id"),),
    ),
    "subjects": EntitySpec(
        entity_type="subjects",
        model=Subject,
        scalar_fields=(
            "subject_code",
            "subject_name",
            "total_mark",
            "credit_points",
            "sync_subject",
            "has_exam",
            "is_finalized",
        ),
        fk_fields={
            "semester_id": ("semester_sync_id", "semesters"),
        },
        natural_key_fields=("subject_code", "semester_id"),
        required_fks=("semester_id",),
        cascade_children=(
            ("assignments", "subject_id"),
            ("examinations", "subject_id"),
            ("exam_settings", "subject_id"),
            ("subject_rules", "subject_id"),
            ("subject_prerequisite", "subject_id"),
            ("subject_prerequisite", "prerequisite_subject_id"),
        ),
    ),
    "subject_prerequisite": EntitySpec(
        entity_type="subject_prerequisite",
        model=SubjectPrerequisite,
        scalar_fields=("custom_text", "is_corequisite"),
        fk_fields={
            "subject_id": ("subject_sync_id", "subjects"),
            "prerequisite_subject_id": ("prerequisite_subject_sync_id", "subjects"),
        },
        natural_key_fields=("subject_id", "prerequisite_subject_id", "custom_text", "is_corequisite"),
        required_fks=("subject_id",),
    ),
    "assignments": EntitySpec(
        entity_type="assignments",
        model=Assignment,
        scalar_fields=(
            "assessment",
            "category",
            "weighted_mark",
            "unweighted_mark",
            "mark_weight",
            "grade_type",
            "is_exam",
        ),
        fk_fields={
            "subject_id": ("subject_sync_id", "subjects"),
        },
        natural_key_fields=("assessment", "subject_id"),
        required_fks=("subject_id",),
    ),
    "examinations": EntitySpec(
        entity_type="examinations",
        model=Examination,
        scalar_fields=("exam_mark", "exam_weight", "exam_type"),
        fk_fields={
            "subject_id": ("subject_sync_id", "subjects"),
        },
        natural_key_fields=("subject_id",),
        required_fks=("subject_id",),
    ),
    "exam_settings": EntitySpec(
        entity_type="exam_settings",
        model=ExamSettings,
        scalar_fields=("ps_exam", "ps_factor"),
        fk_fields={
            "subject_id": ("subject_sync_id", "subjects"),
        },
        natural_key_fields=("subject_id",),
        required_fks=("subject_id",),
    ),
    "subject_rules": EntitySpec(
        entity_type="subject_rules",
        model=SubjectRule,
        scalar_fields=("rule_label", "sql_pattern", "max_count", "weight_each"),
        fk_fields={
            "subject_id": ("subject_sync_id", "subjects"),
        },
        natural_key_fields=("subject_id", "rule_label", "sql_pattern"),
        required_fks=("subject_id",),
    ),
}

MODEL_TO_ENTITY_TYPE: dict[type[SyncFieldsMixin], str] = {
    spec.model: entity_type for entity_type, spec in ENTITY_SPECS.items()
}


def get_entity_spec(entity_type: str) -> EntitySpec:
    """Return the EntitySpec for a given entity_type or raise UnknownEntityTypeError."""
    spec = ENTITY_SPECS.get(entity_type)
    if spec is None:
        raise UnknownEntityTypeError(f"Unknown sync entity_type: {entity_type!r}")
    return spec


def _to_json_value(value: Any) -> Any:
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, datetime):
        return ensure_utc(value).isoformat()
    return value


def serialize_entity(session: Session, obj: SyncFieldsMixin) -> dict[str, Any]:
    """Serialize a synced ORM entity into a portable JSON-compatible dict.

    All local integer foreign keys are translated to their parent's ``sync_id``.
    """
    entity_type = MODEL_TO_ENTITY_TYPE.get(type(obj))
    if entity_type is None:
        raise UnknownEntityTypeError(f"Model {type(obj).__name__} is not registered for sync")
    spec = ENTITY_SPECS[entity_type]

    payload: dict[str, Any] = {}
    for field_name in spec.scalar_fields:
        payload[field_name] = _to_json_value(getattr(obj, field_name))

    for local_fk_col, (sync_key, parent_type) in spec.fk_fields.items():
        fk_id = getattr(obj, local_fk_col)
        if fk_id is None:
            # Check ORM relationship attribute in case parent is newly added in same flush
            rel_name = local_fk_col[:-3] if local_fk_col.endswith("_id") else None
            rel_obj = getattr(obj, rel_name, None) if rel_name else None
            if rel_obj is not None and hasattr(rel_obj, "sync_id"):
                payload[sync_key] = rel_obj.sync_id
            else:
                payload[sync_key] = None
            continue
        parent_model = ENTITY_SPECS[parent_type].model
        parent = session.get(parent_model, fk_id)
        if parent is None:
            # Check pending new objects in the session in case parent hasn't been flushed yet
            parent = next(
                (
                    candidate
                    for candidate in session.new
                    if isinstance(candidate, parent_model) and getattr(candidate, "id", None) == fk_id
                ),
                None,
            )
        payload[sync_key] = parent.sync_id if parent is not None else None

    return payload


def serialize_entity_json(session: Session, obj: SyncFieldsMixin) -> str:
    """Serialize an entity payload into a canonical JSON string."""
    return json.dumps(serialize_entity(session, obj), sort_keys=True)


def resolve_payload_fields(
    session: Session,
    spec: EntitySpec,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Translate a portable payload dict into local ORM column values.

    Resolves ``*_sync_id`` foreign keys into local integer primary keys.
    Raises ``MissingParentError`` if a required parent ``sync_id`` cannot be found.
    """
    resolved: dict[str, Any] = {}

    for field_name in spec.scalar_fields:
        if field_name not in payload:
            continue
        val = payload[field_name]
        if field_name == "user_id" and isinstance(val, str):
            val = uuid.UUID(val.strip())
        resolved[field_name] = val

    for local_fk_col, (sync_key, parent_type) in spec.fk_fields.items():
        if sync_key not in payload:
            if local_fk_col in spec.required_fks:
                raise MissingParentError(
                    f"Missing required foreign key {sync_key!r} for {spec.entity_type}"
                )
            continue

        parent_sync_id = payload[sync_key]
        if parent_sync_id is None:
            if local_fk_col in spec.required_fks:
                raise MissingParentError(
                    f"Null required foreign key {sync_key!r} for {spec.entity_type}"
                )
            resolved[local_fk_col] = None
            continue

        parent_model = ENTITY_SPECS[parent_type].model
        parent_row = session.execute(
            select(parent_model).where(parent_model.sync_id == parent_sync_id)
        ).scalars().first()
        if parent_row is None or parent_row.id is None:
            raise MissingParentError(
                f"Parent {parent_type} with sync_id={parent_sync_id!r} not found"
            )
        resolved[local_fk_col] = parent_row.id

    return resolved


def find_by_natural_key(
    session: Session,
    spec: EntitySpec,
    resolved_fields: dict[str, Any],
) -> Optional[SyncFieldsMixin]:
    """Look up a row (including soft-deleted tombstones) by the entity's natural key."""
    if not spec.natural_key_fields:
        return None
    if not all(k in resolved_fields for k in spec.natural_key_fields):
        return None

    stmt = select(spec.model)
    for col_name in spec.natural_key_fields:
        col_attr = getattr(spec.model, col_name)
        val = resolved_fields[col_name]
        if val is None:
            stmt = stmt.where(col_attr.is_(None))
        else:
            stmt = stmt.where(col_attr == val)

    return session.execute(stmt).scalars().first()


# ---------------------------------------------------------------------------
# Pydantic Wire Schemas
# ---------------------------------------------------------------------------


class SyncOperationIn(BaseModel):
    """Single client-side mutation submitted to /sync/push."""

    op_id: str = Field(min_length=1)
    entity_type: str
    entity_sync_id: str = Field(min_length=1)
    operation: Literal["upsert", "delete"]
    payload: dict[str, Any] = Field(default_factory=dict)
    updated_at: datetime

    @field_validator("entity_type")
    @classmethod
    def _validate_entity_type(cls, value: str) -> str:
        if value not in ENTITY_SPECS:
            raise ValueError(f"Unsupported entity_type: {value!r}")
        return value

    @field_validator("updated_at", mode="before")
    @classmethod
    def _normalize_updated_at(cls, value: Any) -> datetime:
        return parse_utc(value)


class SyncPushRequest(BaseModel):
    """Batch push request from a client node."""

    client_id: str = Field(min_length=1)
    ops: list[SyncOperationIn] = Field(default_factory=list)


class SyncOpResult(BaseModel):
    """Per-operation acknowledgement returned by /sync/push."""

    op_id: str
    entity_type: str
    entity_sync_id: str
    status: Literal["applied", "ignored_stale", "duplicate", "error"]
    change_seq: Optional[int] = None
    received_at: datetime = Field(default_factory=utcnow)
    revived_tombstone: bool = False
    error: Optional[str] = None

    @field_validator("received_at", mode="before")
    @classmethod
    def _normalize_received_at(cls, value: Any) -> datetime:
        return parse_utc(value)


class SyncPushResponse(BaseModel):
    """Batch push response from the server."""

    results: list[SyncOpResult]
    server_time: datetime = Field(default_factory=utcnow)

    @field_validator("server_time", mode="before")
    @classmethod
    def _normalize_server_time(cls, value: Any) -> datetime:
        return parse_utc(value)


class ChangeLogEntryOut(BaseModel):
    """Single delta entry returned by /sync/pull."""

    seq: int
    entity_type: str
    entity_sync_id: str
    operation: Literal["upsert", "delete"]
    payload: dict[str, Any] = Field(default_factory=dict)
    updated_at: datetime
    deleted_at: Optional[datetime] = None
    origin_client_id: Optional[str] = None
    origin_op_id: Optional[str] = None
    received_at: datetime

    @field_validator("updated_at", "received_at", mode="before")
    @classmethod
    def _normalize_required_ts(cls, value: Any) -> datetime:
        return parse_utc(value)

    @field_validator("deleted_at", mode="before")
    @classmethod
    def _normalize_optional_ts(cls, value: Any) -> Optional[datetime]:
        if value is None:
            return None
        return parse_utc(value)


class SyncPullResponse(BaseModel):
    """Paginated delta response returned by /sync/pull."""

    changes: list[ChangeLogEntryOut]
    next_cursor: int
    has_more: bool = False
    server_time: datetime = Field(default_factory=utcnow)

    @field_validator("server_time", mode="before")
    @classmethod
    def _normalize_server_time(cls, value: Any) -> datetime:
        return parse_utc(value)


# ---------------------------------------------------------------------------
# Atomic SQLite .db Snapshot Utilities
# ---------------------------------------------------------------------------


def create_sqlite_snapshot(
    source_db: Path | str,
    dest_db: Path | str,
    *,
    method: Literal["vacuum_into", "backup"] = "vacuum_into",
) -> Path:
    """Create an atomic, consistent SQLite snapshot without raw file copying.

    Supports live WAL-mode databases with uncheckpointed pages. Writes to a
    temporary sibling file first and atomically replaces ``dest_db`` via
    ``os.replace``.
    """
    src_path = Path(source_db).resolve()
    dst_path = Path(dest_db).resolve()
    if not src_path.exists():
        raise FileNotFoundError(f"Source SQLite database not found: {src_path}")

    dst_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dst_path.with_name(f".{dst_path.name}.{uuid.uuid4().hex}.tmp")

    try:
        src_conn = sqlite3.connect(str(src_path), timeout=30.0)
        try:
            if method == "vacuum_into":
                # VACUUM INTO produces a compacted, single-file, transactionally
                # consistent snapshot even when source_db is in WAL mode.
                src_conn.execute("VACUUM INTO ?", (str(tmp_path),))
            elif method == "backup":
                dst_conn = sqlite3.connect(str(tmp_path), timeout=30.0)
                try:
                    src_conn.backup(dst_conn)
                    dst_conn.commit()
                finally:
                    dst_conn.close()
            else:
                raise ValueError(f"Unsupported snapshot method: {method!r}")
        finally:
            src_conn.close()

        os.replace(tmp_path, dst_path)
        return dst_path
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def verify_sqlite_integrity(db_path: Path | str) -> bool:
    """Run SQLite PRAGMA integrity_check and return True iff result is 'ok'."""
    conn = sqlite3.connect(str(Path(db_path).resolve()))
    try:
        rows = conn.execute("PRAGMA integrity_check").fetchall()
        return len(rows) == 1 and rows[0][0] == "ok"
    finally:
        conn.close()


__all__ = [
    "SyncError",
    "UnknownEntityTypeError",
    "MissingParentError",
    "ensure_utc",
    "parse_utc",
    "EntitySpec",
    "SYNC_ENTITY_ORDER",
    "ENTITY_SPECS",
    "MODEL_TO_ENTITY_TYPE",
    "get_entity_spec",
    "serialize_entity",
    "serialize_entity_json",
    "resolve_payload_fields",
    "find_by_natural_key",
    "SyncOperationIn",
    "SyncPushRequest",
    "SyncOpResult",
    "SyncPushResponse",
    "ChangeLogEntryOut",
    "SyncPullResponse",
    "create_sqlite_snapshot",
    "verify_sqlite_integrity",
]
