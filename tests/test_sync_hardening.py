import sqlite3
import tempfile
import uuid
from pathlib import Path
from unittest.mock import patch

import jwt
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlmodel import Session as SQLModelSession, SQLModel

from src.app.main import app
from src.core.services.sync_client import HttpSyncTransport, PureLocalModeError, SyncClient
from src.core.services.sync_hooks import register_sync_hooks, set_sync_meta
from src.presentation.api.deps import get_session

TEST_USER_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
JWT_SECRET = "test-secret-key-at-least-32-bytes-long"


def _make_token(user_id: uuid.UUID = TEST_USER_ID) -> str:
    return jwt.encode({"sub": str(user_id), "role": "authenticated"}, JWT_SECRET, algorithm="HS256")


@pytest.fixture
def hardening_client(tmp_path: Path):
    db_path = tmp_path / "hardening.db"
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    register_sync_hooks(SQLModelSession)
    SessionLocal = sessionmaker(bind=engine, class_=SQLModelSession, expire_on_commit=False)

    def _override_session():
        with SessionLocal() as session:
            yield session

    app.dependency_overrides[get_session] = _override_session
    with TestClient(app) as client:
        try:
            yield client, SessionLocal, tmp_path
        finally:
            app.dependency_overrides.clear()
            engine.dispose()


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/local/status"),
        ("POST", "/local/pure-local"),
        ("POST", "/local/sync-now"),
        ("GET", "/local/snapshot"),
    ],
)
def test_local_endpoints_reject_unauthenticated_requests(hardening_client, method: str, path: str):
    client, _, _ = hardening_client
    resp = client.request(method, path)
    assert resp.status_code in (401, 403, 302, 303)


def test_settings_sync_now_forwards_caller_token(hardening_client, monkeypatch: pytest.MonkeyPatch):
    client, _, _ = hardening_client
    token = _make_token()
    captured_tokens: list[str | None] = []

    monkeypatch.setenv("SYNC_REMOTE_URL", "http://sync.local")

    def _fake_init(
        self,
        base_url: str,
        auth_token: str | None = None,
        token: str | None = None,
        timeout: float = 30.0,
    ):
        forwarded = auth_token if auth_token is not None else token
        captured_tokens.append(forwarded)
        self.base_url = base_url
        self.auth_token = forwarded
        self.timeout = timeout

    with (
        patch.object(HttpSyncTransport, "__init__", _fake_init),
        patch.object(
            SyncClient,
            "sync_now",
            return_value={"pushed": 0, "acked": 0, "applied": 0},
        ),
    ):
        resp = client.post(
            "/settings/sync/now",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            follow_redirects=False,
        )

    assert resp.status_code in (200, 303, 409)
    assert captured_tokens == [token]


def test_local_snapshot_integrity_and_temp_cleanup(hardening_client):
    client, _, tmp_path = hardening_client
    headers = {"Authorization": f"Bearer {_make_token()}"}

    before_files = set(tmp_path.rglob("*"))
    with tempfile.TemporaryDirectory() as tmp_watch:
        watch_dir = Path(tmp_watch)
        resp = client.get("/local/snapshot", headers=headers)
        assert resp.status_code == 200

        snap_path = watch_dir / "snapshot.db"
        snap_path.write_bytes(resp.content)

        conn = sqlite3.connect(snap_path)
        try:
            check = conn.execute("PRAGMA integrity_check;").fetchone()
            assert check == ("ok",)
        finally:
            conn.close()

    after_files = set(tmp_path.rglob("*"))
    assert after_files == before_files


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/api/v1/sync/push"),
        ("GET", "/api/v1/sync/pull"),
        ("POST", "/sync/push"),
        ("GET", "/sync/pull"),
    ],
)
def test_sync_and_alias_routes_match_409_on_pure_local(hardening_client, method: str, path: str):
    client, SessionLocal, _ = hardening_client
    with SessionLocal() as session:
        set_sync_meta(session, "pure_local_mode", "true")
        session.commit()

    headers = {"Authorization": f"Bearer {_make_token()}"}
    with patch("src.presentation.api.routers.sync.SyncServerService", side_effect=PureLocalModeError("Pure Local mode")):
        if method == "POST":
            resp = client.post(path, json={"client_id": "c1", "ops": []}, headers=headers)
        else:
            resp = client.get(path, params={"cursor": 0}, headers=headers)

    assert resp.status_code == 409