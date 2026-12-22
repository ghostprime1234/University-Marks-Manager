"""Unit tests for Slice 1: sync models, 024 migration, sync_schema, and sync_hooks."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from unittest.mock import patch
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel, Session, create_engine

from src.core.services.grade_calculator import GradeCalculator
from src.core.services.sync_hooks import (
    apply_sync_operation,
    apply_sync_push_batch,
    build_client_pull_args,
    is_pure_local_mode,
    pull_changes,
    register_sync_hooks,
    set_pure_local_mode,
    soft_delete_entity,
    suppress_sync_hooks,
    unregister_sync_hooks,
)
from src.core.services.sync_schema import (
    SyncOperationIn,
    SyncPushRequest,
    create_sqlite_snapshot,
    ensure_utc,
    parse_utc,
    verify_sqlite_integrity,
)
from src.infrastructure.db.models import (
    Assignment,
    ChangeLog,
    Course,
    GradeScale,
    Outbox,
    ProcessedOp,
    Semester,
    Subject,
    User,
    UserCourse,
    utcnow,
)


@pytest.fixture()
def hooked_session():
    """Provide an isolated in-memory SQLite session with sync hooks registered."""
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        register_sync_hooks(session)
        try:
            yield session
        finally:
            unregister_sync_hooks(session)
    SQLModel.metadata.drop_all(engine)


def _seed_hierarchy(session: Session) -> dict:
    """Seed User, GradeScales, Course, UserCourse, Semester, Subject with hooks suppressed."""
    user_id = uuid.UUID("22222222-2222-2222-2222-222222222222")
    with suppress_sync_hooks(session):
        user = User(id=user_id, username="syncuser", email="sync@example.com")
        session.add(user)

        scales = [
            GradeScale(scale_name="Standard", grade="HD", label="High Distinction", min_mark=85.0, gpa_point=4.0, band_type="both"),
            GradeScale(scale_name="Standard", grade="D", label="Distinction", min_mark=75.0, gpa_point=3.7, band_type="both"),
            GradeScale(scale_name="Standard", grade="C", label="Credit", min_mark=65.0, gpa_point=3.3, band_type="both"),
            GradeScale(scale_name="Standard", grade="P", label="Pass", min_mark=50.01, gpa_point=2.0, band_type="both"),
            GradeScale(scale_name="Standard", grade="F", label="Fail", min_mark=0.0, gpa_point=0.0, band_type="both"),
        ]
        for sc in scales:
            session.add(sc)
        session.flush()

        course = Course(code="SYNC101", name="Sync Engineering", grading_scale_id=scales[0].id)
        session.add(course)
        session.flush()

        uc = UserCourse(user_id=user_id, course_id=course.id, is_default=True)
        session.add(uc)

        semester = Semester(name="Autumn", year=2026, course_id=course.id)
        session.add(semester)
        session.flush()

        subject = Subject(
            subject_code="COMP1001",
            subject_name="Intro to Sync",
            semester_id=semester.id,
            credit_points=6,
            has_exam=False,
        )
        session.add(subject)
        session.commit()

    return {
        "user": user,
        "scales": scales,
        "course": course,
        "semester": semester,
        "subject": subject,
    }


# ---------------------------------------------------------------------------
# 1. Outbox hooks, pure_local_mode, and loop suppression
# ---------------------------------------------------------------------------


def test_outbox_records_portable_payload_and_respects_suppression_and_pure_local(hooked_session):
    seed = _seed_hierarchy(hooked_session)
    subject = seed["subject"]

    # Creating an Assignment records an outbox entry with subject_sync_id (not local int FK)
    a1 = Assignment(
        assessment="Lab 1",
        subject_id=subject.id,
        weighted_mark=18.0,
        unweighted_mark=90.0,
        mark_weight=20.0,
    )
    hooked_session.add(a1)
    hooked_session.commit()

    outbox_rows = hooked_session.execute(select(Outbox)).scalars().all()
    assert len(outbox_rows) == 1
    row = outbox_rows[0]
    assert row.entity_type == "assignments"
    assert row.entity_sync_id == a1.sync_id
    assert row.operation == "upsert"
    assert row.status == "pending"
    payload = json.loads(row.payload_json)
    assert payload["assessment"] == "Lab 1"
    assert payload["subject_sync_id"] == subject.sync_id
    assert "subject_id" not in payload

    # suppress_sync_hooks prevents loop recording
    with suppress_sync_hooks(hooked_session):
        a2 = Assignment(
            assessment="Pulled Lab",
            subject_id=subject.id,
            weighted_mark=10.0,
            unweighted_mark=50.0,
            mark_weight=20.0,
        )
        hooked_session.add(a2)
        hooked_session.commit()

    assert len(hooked_session.execute(select(Outbox)).scalars().all()) == 1

    # pure_local_mode skips outbox writes
    set_pure_local_mode(hooked_session, True)
    hooked_session.commit()
    assert is_pure_local_mode(hooked_session) is True

    a3 = Assignment(
        assessment="Local Only Lab",
        subject_id=subject.id,
        weighted_mark=15.0,
        unweighted_mark=75.0,
        mark_weight=20.0,
    )
    hooked_session.add(a3)
    hooked_session.commit()
    assert len(hooked_session.execute(select(Outbox)).scalars().all()) == 1


# ---------------------------------------------------------------------------
# 2. Tightening #1: Natural-key resurrection strictly newer than deleted_at + log
# ---------------------------------------------------------------------------


def test_natural_key_resurrection_requires_strictly_newer_than_deleted_at_and_logs(
    hooked_session, caplog
):
    seed = _seed_hierarchy(hooked_session)
    user_id = seed["user"].id
    subject = seed["subject"]

    t0 = datetime(2026, 6, 1, 10, 0, 0, tzinfo=timezone.utc)
    t_del = t0 + timedelta(minutes=5)
    t_older = t_del - timedelta(seconds=1)
    t_equal = t_del
    t_newer = t_del + timedelta(seconds=1)

    orig_sync_id = str(uuid.uuid4())
    with suppress_sync_hooks(hooked_session):
        a = Assignment(
            sync_id=orig_sync_id,
            updated_at=t_del,
            deleted_at=t_del,
            sync_state="synced",
            assessment="Project 1",
            subject_id=subject.id,
            weighted_mark=20.0,
            unweighted_mark=80.0,
            mark_weight=25.0,
        )
        hooked_session.add(a)
        hooked_session.commit()

    # 1) Incoming natural-key match OLDER than deleted_at -> ignored_stale
    res_older = apply_sync_operation(
        hooked_session,
        user_id=user_id,
        client_id="client-A",
        op=SyncOperationIn(
            op_id=str(uuid.uuid4()),
            entity_type="assignments",
            entity_sync_id=str(uuid.uuid4()),
            operation="upsert",
            payload={
                "assessment": "Project 1",
                "subject_sync_id": subject.sync_id,
                "weighted_mark": 22.0,
                "unweighted_mark": 88.0,
                "mark_weight": 25.0,
            },
            updated_at=t_older,
        ),
    )
    hooked_session.commit()
    assert res_older.status == "ignored_stale"
    assert res_older.revived_tombstone is False
    hooked_session.refresh(a)
    assert a.deleted_at is not None

    # 2) Incoming natural-key match EQUAL to deleted_at -> still ignored_stale (must be strictly newer)
    res_equal = apply_sync_operation(
        hooked_session,
        user_id=user_id,
        client_id="client-A",
        op=SyncOperationIn(
            op_id=str(uuid.uuid4()),
            entity_type="assignments",
            entity_sync_id=str(uuid.uuid4()),
            operation="upsert",
            payload={
                "assessment": "Project 1",
                "subject_sync_id": subject.sync_id,
                "weighted_mark": 23.0,
                "unweighted_mark": 92.0,
                "mark_weight": 25.0,
            },
            updated_at=t_equal,
        ),
    )
    hooked_session.commit()
    assert res_equal.status == "ignored_stale"
    assert res_equal.revived_tombstone is False
    hooked_session.refresh(a)
    assert a.deleted_at is not None

    # 3) Incoming natural-key match STRICTLY NEWER than deleted_at -> resurrects & logs note
    revived_sync_id = str(uuid.uuid4())
    with caplog.at_level(logging.INFO, logger="src.core.services.sync_hooks"):
        res_newer = apply_sync_operation(
            hooked_session,
            user_id=user_id,
            client_id="client-B",
            op=SyncOperationIn(
                op_id=str(uuid.uuid4()),
                entity_type="assignments",
                entity_sync_id=revived_sync_id,
                operation="upsert",
                payload={
                    "assessment": "Project 1",
                    "subject_sync_id": subject.sync_id,
                    "weighted_mark": 24.0,
                    "unweighted_mark": 96.0,
                    "mark_weight": 25.0,
                },
                updated_at=t_newer,
            ),
        )
        hooked_session.commit()

    assert res_newer.status == "applied"
    assert res_newer.revived_tombstone is True
    hooked_session.refresh(a)
    assert a.deleted_at is None
    assert a.sync_id == revived_sync_id
    assert a.weighted_mark == 24.0
    assert any("Revived soft-deleted assignments tombstone" in rec.message for rec in caplog.records)


# ---------------------------------------------------------------------------
# 3. Tightening #2: UTC normalization, received_at, and partial-ack exclude_client_id
# ---------------------------------------------------------------------------


def test_utc_normalization_and_server_received_at_clock_skew(hooked_session):
    seed = _seed_hierarchy(hooked_session)
    user_id = seed["user"].id
    subject = seed["subject"]

    # Client sends a non-UTC offset timestamp (+11:00) skewed 2 hours in the past
    skewed_client_ts = "2026-06-01T12:00:00+11:00"
    expected_utc = datetime(2026, 6, 1, 1, 0, 0, tzinfo=timezone.utc)

    op = SyncOperationIn(
        op_id="op-utc-skew-1",
        entity_type="assignments",
        entity_sync_id=str(uuid.uuid4()),
        operation="upsert",
        payload={
            "assessment": "Quiz 1",
            "subject_sync_id": subject.sync_id,
            "weighted_mark": 9.0,
            "unweighted_mark": 90.0,
            "mark_weight": 10.0,
        },
        updated_at=skewed_client_ts,
    )
    assert op.updated_at == expected_utc
    assert op.updated_at.tzinfo == timezone.utc

    before_apply = utcnow()
    res = apply_sync_operation(
        hooked_session,
        user_id=user_id,
        client_id="client-skewed",
        op=op,
    )
    hooked_session.commit()
    after_apply = utcnow()

    assert res.status == "applied"
    assert before_apply <= res.received_at <= after_apply

    proc = hooked_session.get(ProcessedOp, "op-utc-skew-1")
    assert proc is not None
    assert before_apply <= ensure_utc(proc.received_at) <= after_apply

    cl = hooked_session.get(ChangeLog, res.change_seq)
    assert cl is not None
    assert ensure_utc(cl.updated_at) == expected_utc
    assert before_apply <= ensure_utc(cl.received_at) <= after_apply
    # Server received_at is clearly distinct from skewed client updated_at
    assert ensure_utc(cl.received_at) != ensure_utc(cl.updated_at)

    # Replaying same op_id returns duplicate idempotently
    dup = apply_sync_operation(
        hooked_session,
        user_id=user_id,
        client_id="client-skewed",
        op=op,
    )
    assert dup.status == "duplicate"
    assert dup.change_seq == res.change_seq


def test_exclude_client_id_does_not_hide_partially_acked_push(hooked_session):
    seed = _seed_hierarchy(hooked_session)
    user_id = seed["user"].id
    subject = seed["subject"]

    t1 = datetime(2026, 6, 2, 10, 0, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 6, 2, 10, 1, 0, tzinfo=timezone.utc)
    t3 = datetime(2026, 6, 2, 10, 2, 0, tzinfo=timezone.utc)

    # Client A pushes two ops (op-a1 and op-a2); Client B pushes op-b1
    push_a = SyncPushRequest(
        client_id="client-A",
        ops=[
            SyncOperationIn(
                op_id="op-a1",
                entity_type="assignments",
                entity_sync_id=str(uuid.uuid4()),
                operation="upsert",
                payload={"assessment": "A1", "subject_sync_id": subject.sync_id, "mark_weight": 10.0},
                updated_at=t1,
            ),
            SyncOperationIn(
                op_id="op-a2",
                entity_type="assignments",
                entity_sync_id=str(uuid.uuid4()),
                operation="upsert",
                payload={"assessment": "A2", "subject_sync_id": subject.sync_id, "mark_weight": 10.0},
                updated_at=t2,
            ),
        ],
    )
    apply_sync_push_batch(hooked_session, user_id=user_id, request=push_a)

    push_b = SyncPushRequest(
        client_id="client-B",
        ops=[
            SyncOperationIn(
                op_id="op-b1",
                entity_type="assignments",
                entity_sync_id=str(uuid.uuid4()),
                operation="upsert",
                payload={"assessment": "B1", "subject_sync_id": subject.sync_id, "mark_weight": 10.0},
                updated_at=t3,
            ),
        ],
    )
    apply_sync_push_batch(hooked_session, user_id=user_id, request=push_b)

    # Simulate partial ack on Client A: op-a1 is acked in local outbox, op-a2 is still pending
    with suppress_sync_hooks(hooked_session):
        hooked_session.add(
            Outbox(
                op_id="op-a1",
                entity_type="assignments",
                entity_sync_id="dummy-1",
                operation="upsert",
                status="acked",
            )
        )
        hooked_session.add(
            Outbox(
                op_id="op-a2",
                entity_type="assignments",
                entity_sync_id="dummy-2",
                operation="upsert",
                status="pending",
            )
        )
        hooked_session.commit()

    pull_args = build_client_pull_args(hooked_session, "client-A")
    assert pull_args["exclude_client_id"] == "client-A"
    assert pull_args["unacked_op_ids"] == {"op-a2"}

    pull_resp = pull_changes(hooked_session, user_id=user_id, since_seq=0, **pull_args)
    returned_op_ids = [c.origin_op_id for c in pull_resp.changes]

    # op-a1 was acked -> safely excluded; op-a2 was NOT acked -> MUST NOT be hidden; op-b1 -> included
    assert "op-a1" not in returned_op_ids
    assert "op-a2" in returned_op_ids
    assert "op-b1" in returned_op_ids

    # Also verify explicit acked_op_ids allowlist mode
    pull_explicit = pull_changes(
        hooked_session,
        user_id=user_id,
        since_seq=0,
        exclude_client_id="client-A",
        acked_op_ids={"op-a1"},
    )
    assert [c.origin_op_id for c in pull_explicit.changes] == ["op-a2", "op-b1"]


# ---------------------------------------------------------------------------
# 4. Tightening #3: Deferred recalculation & Subject delete WAM/GPA + no orphan outbox
# ---------------------------------------------------------------------------


def test_deferred_recalculation_runs_after_commit_not_during_flush(hooked_session):
    seed = _seed_hierarchy(hooked_session)
    subject = seed["subject"]

    call_log: list[int] = []
    original_sync_total = GradeCalculator.sync_subject_total

    def spy_sync_total(self, subject_id: int, min_category_threshold=None):
        call_log.append(subject_id)
        return original_sync_total(self, subject_id, min_category_threshold=min_category_threshold)

    with patch.object(GradeCalculator, "sync_subject_total", spy_sync_total):
        a = Assignment(
            assessment="Final Report",
            subject_id=subject.id,
            weighted_mark=88.0,
            unweighted_mark=88.0,
            mark_weight=100.0,
        )
        hooked_session.add(a)
        hooked_session.flush()
        # Must NOT have run during flush
        assert call_log == []

        hooked_session.commit()
        # Must have run exactly once after commit
        assert call_log == [subject.id]

    hooked_session.refresh(subject)
    assert subject.total_mark == 88.0
    assert subject.is_finalized is True


def test_deleting_subject_excludes_from_wam_gpa_and_leaves_no_orphaned_outbox(hooked_session):
    seed = _seed_hierarchy(hooked_session)
    course = seed["course"]
    semester = seed["semester"]
    subj1 = seed["subject"]

    # Create second subject and grade both subjects via assignments
    subj2 = Subject(
        subject_code="COMP1002",
        subject_name="Systems",
        semester_id=semester.id,
        credit_points=6,
        has_exam=False,
    )
    hooked_session.add(subj2)
    hooked_session.commit()

    a1 = Assignment(
        assessment="Project",
        subject_id=subj1.id,
        weighted_mark=90.0,
        unweighted_mark=90.0,
        mark_weight=100.0,
    )
    a2 = Assignment(
        assessment="Project",
        subject_id=subj2.id,
        weighted_mark=70.0,
        unweighted_mark=70.0,
        mark_weight=100.0,
    )
    hooked_session.add(a1)
    hooked_session.add(a2)
    hooked_session.commit()

    calc = GradeCalculator(hooked_session)
    # Before deletion: WAM = (90*6 + 70*6) / 12 = 80.0; GPA = (4.0*6 + 3.3*6) / 12 = 3.65
    assert calc.calculate_wam(course.id) == 80.0
    assert calc.calculate_gpa(course.id) == 3.65

    # Verify subj2 and a2 currently have pending outbox rows
    pending_before = hooked_session.execute(
        select(Outbox).where(Outbox.status == "pending")
    ).scalars().all()
    assert any(o.entity_sync_id == a2.sync_id for o in pending_before)

    # Soft-delete subj2 (cascading to a2) and verify sync_subject_total skips deleted subject_id
    recalc_calls: list[int] = []
    original_sync_total = GradeCalculator.sync_subject_total

    def spy_sync_total(self, subject_id: int, min_category_threshold=None):
        recalc_calls.append(subject_id)
        return original_sync_total(self, subject_id, min_category_threshold=min_category_threshold)

    with patch.object(GradeCalculator, "sync_subject_total", spy_sync_total):
        soft_delete_entity(hooked_session, subj2)
        hooked_session.commit()

    assert subj2.id not in recalc_calls

    # After deletion: WAM and GPA cleanly exclude subj2 -> only subj1 (90.0, HD=4.0)
    assert calc.calculate_wam(course.id) == 90.0
    assert calc.calculate_gpa(course.id) == 4.0

    # No orphaned outbox rows for subj2's child assignment a2, and no stale upsert for subj2
    pending_after = hooked_session.execute(
        select(Outbox).where(Outbox.status == "pending")
    ).scalars().all()
    assert not any(o.entity_sync_id == a2.sync_id for o in pending_after)
    subj2_ops = [o for o in pending_after if o.entity_sync_id == subj2.sync_id]
    assert len(subj2_ops) == 1
    assert subj2_ops[0].operation == "delete"


# ---------------------------------------------------------------------------
# 5. Tightening #4: Atomic SQLite .db snapshot & Alembic Postgres DDL checks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("method", ["vacuum_into", "backup"])
def test_atomic_sqlite_snapshot_in_wal_mode(tmp_path: Path, method: str):
    src_db = tmp_path / "live_marks.db"
    dst_db = tmp_path / "snapshots" / "marks_backup.db"

    # Populate a WAL-mode database with uncheckpointed writes
    conn = sqlite3.connect(str(src_db))
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA wal_autocheckpoint=0;")  # keep committed pages in -wal
    conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT NOT NULL);")
    conn.execute("INSERT INTO items (name) VALUES ('alpha'), ('beta'), ('gamma');")
    conn.commit()

    # Pre-create an existing file at dst_db to verify atomic overwrite
    dst_db.parent.mkdir(parents=True, exist_ok=True)
    dst_db.write_bytes(b"corrupt-previous-file")

    # Keep reader/WAL connection open while taking snapshot
    snapshot_path = create_sqlite_snapshot(src_db, dst_db, method=method)  # type: ignore[arg-type]
    conn.close()

    assert snapshot_path == dst_db.resolve()
    assert dst_db.exists()
    assert verify_sqlite_integrity(dst_db) is True

    # Verify all committed rows from WAL are present in the snapshot
    snap_conn = sqlite3.connect(str(dst_db))
    try:
        rows = snap_conn.execute("SELECT name FROM items ORDER BY id").fetchall()
    finally:
        snap_conn.close()
    assert [r[0] for r in rows] == ["alpha", "beta", "gamma"]

    # Ensure no leftover temporary files remain
    leftover_tmps = list(dst_db.parent.glob("*.tmp"))
    assert leftover_tmps == []


def test_alembic_024_postgres_offline_ddl():
    repo_root = Path(__file__).resolve().parents[1]
    alembic_dir = repo_root / "alembic"

    env = os.environ.copy()
    env["DATABASE_URL"] = "postgresql+psycopg://postgres:postgres@localhost:5432/postgres"

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "alembic",
            "upgrade",
            "023_supabase_auth:024_add_sync_metadata",
            "--sql",
        ],
        cwd=str(alembic_dir),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"alembic --sql failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    ddl = proc.stdout

    # Verify Postgres BIGINT/BIGSERIAL and TIMESTAMPTZ DDL
    assert "BIGSERIAL NOT NULL" in ddl
    assert "change_seq BIGINT" in ddl
    assert "TIMESTAMP WITH TIME ZONE" in ddl
    assert "gen_random_uuid()::text" in ddl
    assert "origin_op_id VARCHAR" in ddl
    assert "ix_change_log_origin_op_id" in ddl

    for table in (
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
    ):
        assert f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS sync_id VARCHAR" in ddl

    for sync_table in ("outbox", "sync_meta", "processed_ops", "change_log"):
        assert f"CREATE TABLE {sync_table}" in ddl
