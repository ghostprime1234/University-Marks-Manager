"""Integration tests for Slice 2: SyncServerService, SyncClient, PrePushGuard, /sync & /local routes, and /settings UI."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import uuid

from fastapi.testclient import TestClient
import jwt
import pytest
from sqlalchemy import select
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel, Session, create_engine

from src.app.main import app
from src.core.services.sync_client import (
    HttpSyncTransport,
    PureLocalModeError,
    SyncClient,
)
from src.core.services.sync_hooks import (
    register_sync_hooks,
    soft_delete_entity,
    suppress_sync_hooks,
    unregister_sync_hooks,
)
from src.infrastructure.db.models import (
    Assignment,
    ChangeLog,
    Course,
    GradeScale,
    Outbox,
    Semester,
    Subject,
    User,
    UserCourse,
)
from src.presentation.api.deps import get_session


TEST_USER_ID = uuid.UUID("33333333-3333-3333-3333-333333333333")


def _make_token(user_id: uuid.UUID = TEST_USER_ID) -> str:
    payload = {
        "sub": str(user_id),
        "email": "sync_int@example.com",
        "role": "authenticated",
    }
    return jwt.encode(payload, "test-secret-key-at-least-32-bytes-long", algorithm="HS256")


def _auth_headers(user_id: uuid.UUID = TEST_USER_ID) -> dict[str, str]:
    return {"Authorization": f"Bearer {_make_token(user_id)}"}


def _new_memory_engine():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    return engine


def _seed_shared_hierarchy(
    session: Session,
    *,
    scale_sync_id: str,
    course_sync_id: str,
    uc_sync_id: str,
    sem_sync_id: str,
    subj_sync_id: str,
) -> dict:
    """Seed an identical base hierarchy (with matching sync_ids) on server or client DB."""
    with suppress_sync_hooks(session):
        user = User(id=TEST_USER_ID, username="sync_int_user", email="sync_int@example.com")
        session.add(user)

        scale = GradeScale(
            sync_id=scale_sync_id,
            scale_name="Standard",
            grade="HD",
            label="High Distinction",
            min_mark=85.0,
            gpa_point=4.0,
            band_type="both",
        )
        session.add(scale)
        session.flush()

        course = Course(
            sync_id=course_sync_id,
            code="INT101",
            name="Integration Systems",
            grading_scale_id=scale.id,
        )
        session.add(course)
        session.flush()

        uc = UserCourse(
            sync_id=uc_sync_id,
            user_id=TEST_USER_ID,
            course_id=course.id,
            is_default=True,
        )
        session.add(uc)

        semester = Semester(
            sync_id=sem_sync_id,
            name="Spring",
            year=2026,
            course_id=course.id,
        )
        session.add(semester)
        session.flush()

        subject = Subject(
            sync_id=subj_sync_id,
            subject_code="COMP2001",
            subject_name="Distributed Sync",
            semester_id=semester.id,
            credit_points=6,
            has_exam=False,
        )
        session.add(subject)
        session.commit()

    return {
        "user": user,
        "scale": scale,
        "course": course,
        "semester": semester,
        "subject": subject,
    }


@pytest.fixture()
def sync_env():
    """Spin up an isolated server DB + FastAPI TestClient and shared hierarchy IDs."""
    server_engine = _new_memory_engine()
    ids = {
        "scale_sync_id": str(uuid.uuid4()),
        "course_sync_id": str(uuid.uuid4()),
        "uc_sync_id": str(uuid.uuid4()),
        "sem_sync_id": str(uuid.uuid4()),
        "subj_sync_id": str(uuid.uuid4()),
    }

    with Session(server_engine) as seed_sess:
        _seed_shared_hierarchy(seed_sess, **ids)

    def override_get_session():
        with Session(server_engine) as s:
            yield s

    app.dependency_overrides[get_session] = override_get_session
    with TestClient(app) as test_client:
        yield {
            "engine": server_engine,
            "client": test_client,
            "ids": ids,
        }
    app.dependency_overrides.clear()
    SQLModel.metadata.drop_all(server_engine)


# ---------------------------------------------------------------------------
# 1. Duplicate op_id retries via /api/v2/sync/push and /sync/push alias
# ---------------------------------------------------------------------------


def test_duplicate_op_id_retries_via_api_and_alias(sync_env):
    tc: TestClient = sync_env["client"]
    subj_sync_id = sync_env["ids"]["subj_sync_id"]
    op_id = f"op-retry-{uuid.uuid4().hex}"
    assign_sync_id = str(uuid.uuid4())

    body = {
        "client_id": "client-retry",
        "ops": [
            {
                "op_id": op_id,
                "entity_type": "assignments",
                "entity_sync_id": assign_sync_id,
                "operation": "upsert",
                "payload": {
                    "assessment": "Retryable Lab",
                    "subject_sync_id": subj_sync_id,
                    "weighted_mark": 19.0,
                    "unweighted_mark": 95.0,
                    "mark_weight": 20.0,
                },
                "updated_at": "2026-06-10T08:00:00Z",
            }
        ],
    }

    r1 = tc.post("/api/v2/sync/push", json=body, headers=_auth_headers())
    assert r1.status_code == 200
    res1 = r1.json()["results"][0]
    assert res1["status"] == "applied"
    assert res1["change_seq"] == 1

    # Retry the exact same op_id against the /sync/push alias
    r2 = tc.post("/sync/push", json=body, headers=_auth_headers())
    assert r2.status_code == 200
    res2 = r2.json()["results"][0]
    assert res2["status"] == "duplicate"
    assert res2["change_seq"] == 1

    with Session(sync_env["engine"]) as s:
        assert len(s.execute(select(ChangeLog)).scalars().all()) == 1
        assert len(s.execute(select(Assignment)).scalars().all()) == 1


# ---------------------------------------------------------------------------
# 2. Cursor pagination across /api/v2/sync/pull and /sync/pull alias
# ---------------------------------------------------------------------------


def test_cursor_pagination_across_api_and_alias(sync_env):
    tc: TestClient = sync_env["client"]
    subj_sync_id = sync_env["ids"]["subj_sync_id"]
    base_ts = datetime(2026, 6, 11, 9, 0, 0, tzinfo=timezone.utc)

    expected_sync_ids = [str(uuid.uuid4()) for _ in range(5)]
    ops = [
        {
            "op_id": f"op-page-{i}",
            "entity_type": "assignments",
            "entity_sync_id": expected_sync_ids[i],
            "operation": "upsert",
            "payload": {
                "assessment": f"Quiz {i + 1}",
                "subject_sync_id": subj_sync_id,
                "weighted_mark": float(i + 1),
                "unweighted_mark": float((i + 1) * 10),
                "mark_weight": 10.0,
            },
            "updated_at": (base_ts + timedelta(seconds=i)).isoformat(),
        }
        for i in range(5)
    ]

    push_r = tc.post(
        "/api/v2/sync/push",
        json={"client_id": "client-pager", "ops": ops},
        headers=_auth_headers(),
    )
    assert push_r.status_code == 200

    # Page 1 via /api/v2/sync/pull
    p1 = tc.get("/api/v2/sync/pull", params={"since": 0, "limit": 2}, headers=_auth_headers())
    assert p1.status_code == 200
    d1 = p1.json()
    assert len(d1["changes"]) == 2
    assert d1["has_more"] is True
    assert d1["next_cursor"] == d1["changes"][-1]["seq"]

    # Page 2 via /sync/pull alias
    p2 = tc.get(
        "/sync/pull",
        params={"since": d1["next_cursor"], "limit": 2},
        headers=_auth_headers(),
    )
    assert p2.status_code == 200
    d2 = p2.json()
    assert len(d2["changes"]) == 2
    assert d2["has_more"] is True
    assert d2["next_cursor"] == d2["changes"][-1]["seq"]

    # Page 3 via /api/v2/sync/pull
    p3 = tc.get(
        "/api/v2/sync/pull",
        params={"since": d2["next_cursor"], "limit": 2},
        headers=_auth_headers(),
    )
    assert p3.status_code == 200
    d3 = p3.json()
    assert len(d3["changes"]) == 1
    assert d3["has_more"] is False

    all_changes = d1["changes"] + d2["changes"] + d3["changes"]
    assert [c["entity_sync_id"] for c in all_changes] == expected_sync_ids
    seqs = [c["seq"] for c in all_changes]
    assert seqs == sorted(seqs) and len(set(seqs)) == 5


# ---------------------------------------------------------------------------
# 3. Two-client LWW convergence via SyncClient + HttpSyncTransport
# ---------------------------------------------------------------------------


def test_two_client_lww_convergence(sync_env):
    tc: TestClient = sync_env["client"]
    ids = sync_env["ids"]
    token = _make_token()

    engine_a = _new_memory_engine()
    engine_b = _new_memory_engine()
    try:
        with Session(engine_a) as sess_a, Session(engine_b) as sess_b:
            seed_a = _seed_shared_hierarchy(sess_a, **ids)
            seed_b = _seed_shared_hierarchy(sess_b, **ids)
            register_sync_hooks(sess_a)
            register_sync_hooks(sess_b)

            client_a = SyncClient(
                sess_a,
                transport=HttpSyncTransport(http_client=tc, auth_token=token),
                client_id="client-A",
            )
            client_b = SyncClient(
                sess_b,
                transport=HttpSyncTransport(http_client=tc, auth_token=token),
                client_id="client-B",
            )

            shared_assign_sync_id = str(uuid.uuid4())
            t_older = datetime(2026, 6, 12, 10, 0, 0, tzinfo=timezone.utc)
            t_newer = datetime(2026, 6, 12, 10, 5, 0, tzinfo=timezone.utc)

            # Client A creates the assignment with an older timestamp (mark 30)
            a_local = Assignment(
                sync_id=shared_assign_sync_id,
                updated_at=t_older,
                assessment="Midterm",
                subject_id=seed_a["subject"].id,
                weighted_mark=30.0,
                unweighted_mark=60.0,
                mark_weight=50.0,
            )
            sess_a.add(a_local)
            sess_a.commit()

            # Client B creates the same assignment with a newer timestamp (mark 42)
            b_local = Assignment(
                sync_id=shared_assign_sync_id,
                updated_at=t_newer,
                assessment="Midterm",
                subject_id=seed_b["subject"].id,
                weighted_mark=42.0,
                unweighted_mark=84.0,
                mark_weight=50.0,
            )
            sess_b.add(b_local)
            sess_b.commit()

            # Client B pushes first, then Client A syncs (push stale -> ignored_stale, pull newer -> converges!)
            summary_b = client_b.sync_now()
            assert summary_b["acked"] == 1

            summary_a = client_a.sync_now()
            assert summary_a["acked"] == 1
            assert summary_a["applied"] == 1

            sess_a.refresh(a_local)
            sess_b.refresh(b_local)
            assert a_local.weighted_mark == 42.0
            assert b_local.weighted_mark == 42.0

            sess_a.refresh(seed_a["subject"])
            sess_b.refresh(seed_b["subject"])
            assert seed_a["subject"].total_mark == 42.0
            assert seed_b["subject"].total_mark == 42.0

            unregister_sync_hooks(sess_a)
            unregister_sync_hooks(sess_b)
    finally:
        SQLModel.metadata.drop_all(engine_a)
        SQLModel.metadata.drop_all(engine_b)


# ---------------------------------------------------------------------------
# 4. Pure Local guard behavior (PureLocalModeError -> HTTP 409)
# ---------------------------------------------------------------------------


def test_pure_local_guard_returns_http_409_and_raises_error(sync_env, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("SYNC_REMOTE_URL", raising=False)
    tc: TestClient = sync_env["client"]
    headers = _auth_headers()

    # Enable Pure Local mode via /local/pure-local
    toggle_on = tc.post("/local/pure-local", json={"enabled": True}, headers=headers)
    assert toggle_on.status_code == 200
    assert toggle_on.json()["pure_local_mode"] is True

    status_resp = tc.get("/local/status", headers=headers)
    assert status_resp.status_code == 200
    assert status_resp.json()["pure_local_mode"] is True

    # All sync push/pull/sync-now endpoints MUST return HTTP 409 Conflict
    push_body = {"client_id": "client-blocked", "ops": []}
    assert tc.post("/api/v2/sync/push", json=push_body, headers=headers).status_code == 409
    assert tc.post("/sync/push", json=push_body, headers=headers).status_code == 409
    assert tc.get("/api/v2/sync/pull", headers=headers).status_code == 409
    assert tc.get("/sync/pull", headers=headers).status_code == 409
    assert tc.post("/local/sync-now", headers=headers).status_code == 409

    # Direct SyncClient PrePushGuard raises PureLocalModeError
    with Session(sync_env["engine"]) as sess:
        sc = SyncClient(sess, transport=HttpSyncTransport(http_client=tc, auth_token=_make_token()))
        with pytest.raises(PureLocalModeError):
            sc.push_pending()
        with pytest.raises(PureLocalModeError):
            sc.sync_now()

    # Disable Pure Local mode -> sync endpoints resume returning 200
    toggle_off = tc.post("/local/pure-local", json={"enabled": False}, headers=headers)
    assert toggle_off.status_code == 200
    assert toggle_off.json()["pure_local_mode"] is False

    assert tc.post("/api/v2/sync/push", json=push_body, headers=headers).status_code == 200
    assert tc.get("/api/v2/sync/pull", headers=headers).status_code == 200
    assert tc.post("/local/sync-now", headers=headers).status_code == 200


# ---------------------------------------------------------------------------
# 5. Offline create-then-delete of the same entity before pushing
# ---------------------------------------------------------------------------


def test_offline_create_then_delete_before_push_tombstone_clean(sync_env):
    tc: TestClient = sync_env["client"]
    ids = sync_env["ids"]
    token = _make_token()

    engine_a = _new_memory_engine()
    engine_b = _new_memory_engine()
    try:
        with Session(engine_a) as sess_a, Session(engine_b) as sess_b:
            seed_a = _seed_shared_hierarchy(sess_a, **ids)
            _seed_shared_hierarchy(sess_b, **ids)
            register_sync_hooks(sess_a)
            register_sync_hooks(sess_b)

            # Client A creates an Assignment while offline
            ephemeral = Assignment(
                assessment="Draft Essay",
                subject_id=seed_a["subject"].id,
                weighted_mark=15.0,
                unweighted_mark=75.0,
                mark_weight=20.0,
            )
            sess_a.add(ephemeral)
            sess_a.commit()
            ephemeral_sync_id = ephemeral.sync_id

            # Still offline before pushing: Client A soft-deletes the same Assignment
            soft_delete_entity(sess_a, ephemeral)
            sess_a.commit()

            # Outbox should have compacted the pending upsert away, leaving only a single delete tombstone
            pending = sess_a.execute(
                select(Outbox).where(Outbox.status == "pending")
            ).scalars().all()
            assert len(pending) == 1
            assert pending[0].entity_sync_id == ephemeral_sync_id
            assert pending[0].operation == "delete"

            # Client A pushes to the server (where ephemeral_sync_id NEVER existed)
            client_a = SyncClient(
                sess_a,
                transport=HttpSyncTransport(http_client=tc, auth_token=token),
                client_id="client-A-offline",
            )
            summary_a = client_a.sync_now()
            assert summary_a["pushed"] == 1
            assert summary_a["acked"] == 1
            assert summary_a["failed"] == 0

            # Server recorded the tombstone cleanly in change_log with no ghost Assignment row
            with Session(sync_env["engine"]) as server_sess:
                cl_rows = server_sess.execute(
                    select(ChangeLog).where(ChangeLog.entity_sync_id == ephemeral_sync_id)
                ).scalars().all()
                assert len(cl_rows) == 1
                assert cl_rows[0].operation == "delete"
                assert cl_rows[0].deleted_at is not None
                assert server_sess.execute(select(Assignment)).scalars().all() == []

            # Client B pulls the tombstone and handles it cleanly without error
            client_b = SyncClient(
                sess_b,
                transport=HttpSyncTransport(http_client=tc, auth_token=token),
                client_id="client-B-peer",
            )
            summary_b = client_b.sync_now()
            assert summary_b["pulled"] == 1
            assert sess_b.execute(select(Assignment)).scalars().all() == []

            unregister_sync_hooks(sess_a)
            unregister_sync_hooks(sess_b)
    finally:
        SQLModel.metadata.drop_all(engine_a)
        SQLModel.metadata.drop_all(engine_b)


# ---------------------------------------------------------------------------
# 6. /settings UI Pure Local toggle + Sync Now + existing JSON export intact
# ---------------------------------------------------------------------------


def test_settings_ui_pure_local_toggle_sync_now_and_existing_export_intact(sync_env):
    tc: TestClient = sync_env["client"]
    headers = _auth_headers()

    # Initial /settings render includes Offline & Sync card with Pure Local OFF
    page = tc.get("/settings", headers=headers)
    assert page.status_code == 200
    assert "Offline &amp; Sync" in page.text
    assert "Pure Local: OFF" in page.text
    assert 'id="sync-now-btn"' in page.text
    assert "/api/v2/export" in page.text

    # Toggle Pure Local ON via /settings form
    r_on = tc.post("/settings/sync/pure-local", data={"enabled": "true"}, headers=headers, follow_redirects=False)
    assert r_on.status_code == 303
    assert r_on.headers["location"] == "/settings"

    page_on = tc.get("/settings", headers=headers)
    assert page_on.status_code == 200
    assert "Pure Local: ON" in page_on.text

    # /settings/sync/now with Accept: application/json returns 409 while Pure Local is ON
    r_sync_blocked = tc.post("/settings/sync/now", headers={**headers, "Accept": "application/json"})
    assert r_sync_blocked.status_code == 409

    # Toggle Pure Local OFF via /settings form
    r_off = tc.post("/settings/sync/pure-local", data={"enabled": "false"}, headers=headers, follow_redirects=False)
    assert r_off.status_code == 303
    page_off = tc.get("/settings", headers=headers)
    assert "Pure Local: OFF" in page_off.text

    # Existing JSON export endpoint remains intact
    exp = tc.get("/api/v2/export", headers=headers)
    assert exp.status_code == 200
    exported = exp.json()
    assert "semesters" in exported
    assert "subjects" in exported
    assert len(exported["subjects"]) == 1
