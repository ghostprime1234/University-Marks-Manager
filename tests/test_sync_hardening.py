import base64
import json
import logging
import os
import sqlite3
import tempfile
import uuid
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
from itsdangerous import TimestampSigner
import jwt
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlmodel import Session as SQLModelSession, SQLModel

from src.app.main import app
from src.core.services.sync_client import HttpSyncTransport, PureLocalModeError, SyncClient
from src.core.services.sync_schema import SyncPushRequest
from src.core.services.sync_hooks import (
    _after_commit,
    _after_flush,
    _before_flush,
    register_sync_hooks,
    set_sync_meta,
    unregister_sync_hooks,
)
from src.infrastructure.db.engine import get_session as engine_get_session, session_scope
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
    captured_prefixes: list[str] = []

    monkeypatch.setenv("SYNC_REMOTE_URL", "http://sync.local")
    monkeypatch.delenv("SYNC_API_PREFIX", raising=False)
    monkeypatch.setenv("API_VERSION", "2")

    def _fake_init(
        self,
        base_url: str,
        auth_token: str | None = None,
        token: str | None = None,
        api_prefix: str = "/api/v2/sync",
        timeout: float = 30.0,
    ):
        forwarded = auth_token if auth_token is not None else token
        captured_tokens.append(forwarded)
        captured_prefixes.append(api_prefix)
        self.base_url = base_url
        self.auth_token = forwarded
        self.api_prefix = api_prefix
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
    assert captured_prefixes == ["/api/v2/sync"]


@pytest.mark.parametrize(
    ("sync_api_prefix", "api_version", "expected_prefix"),
    [
        (None, None, "/api/v2/sync"),
        (None, "2", "/api/v2/sync"),
        (None, "v2", "/api/v2/sync"),
        ("/api/v2/sync", "1", "/api/v2/sync"),
        ("/custom/sync/", "2", "/custom/sync"),
    ],
)
def test_settings_sync_now_uses_configured_api_prefix(
    hardening_client,
    monkeypatch: pytest.MonkeyPatch,
    sync_api_prefix: str | None,
    api_version: str | None,
    expected_prefix: str,
):
    client, _, _ = hardening_client
    token = _make_token()
    captured_prefixes: list[str] = []

    monkeypatch.setenv("SYNC_REMOTE_URL", "http://sync.local")
    if sync_api_prefix is None:
        monkeypatch.delenv("SYNC_API_PREFIX", raising=False)
    else:
        monkeypatch.setenv("SYNC_API_PREFIX", sync_api_prefix)
    if api_version is None:
        monkeypatch.delenv("API_VERSION", raising=False)
    else:
        monkeypatch.setenv("API_VERSION", api_version)

    def _fake_init(
        self,
        base_url: str,
        auth_token: str | None = None,
        api_prefix: str = "/api/v2/sync",
        timeout: float = 30.0,
    ):
        captured_prefixes.append(api_prefix)
        self.base_url = base_url
        self.auth_token = auth_token
        self.api_prefix = api_prefix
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
            headers={"Authorization": f"Bearer {token}"},
            follow_redirects=False,
        )

    assert resp.status_code == 303
    assert captured_prefixes == [expected_prefix]


def test_settings_sync_now_browser_cookie_and_session_auth(
    hardening_client,
    monkeypatch: pytest.MonkeyPatch,
):
    client, _, _ = hardening_client
    token = _make_token()
    captured_tokens: list[str | None] = []

    monkeypatch.setenv("SYNC_REMOTE_URL", "http://sync.local")
    monkeypatch.delenv("SYNC_API_PREFIX", raising=False)
    monkeypatch.setenv("API_VERSION", "2")

    def _fake_init(
        self,
        base_url: str,
        auth_token: str | None = None,
        api_prefix: str = "/api/v2/sync",
        timeout: float = 30.0,
    ):
        captured_tokens.append(auth_token)
        self.base_url = base_url
        self.auth_token = auth_token
        self.api_prefix = api_prefix
        self.timeout = timeout

    with (
        patch.object(HttpSyncTransport, "__init__", _fake_init),
        patch.object(
            SyncClient,
            "sync_now",
            return_value={"pushed": 0, "acked": 0, "applied": 0},
        ),
    ):
        # 1. Browser form POST carrying sb_access_token cookie (no Authorization header)
        client.cookies.set("sb_access_token", token)
        resp_cookie = client.post("/settings/sync/now", follow_redirects=False)
        assert resp_cookie.status_code == 303

        # 2. Browser form POST carrying only Starlette session cookie populated via /auth/session
        client.cookies.clear()
        sess_resp = client.post("/auth/session", json={"access_token": token})
        assert sess_resp.status_code == 200
        resp_session = client.post("/settings/sync/now", follow_redirects=False)
        assert resp_session.status_code == 303

    assert captured_tokens == [token, token]


def _make_session_cookie(data: dict) -> str:
    secret = os.environ["SESSION_SECRET_KEY"]
    signer = TimestampSigner(secret)
    payload = base64.b64encode(json.dumps(data).encode("utf-8"))
    return signer.sign(payload).decode("utf-8")


def test_settings_sync_now_401_flash_message_with_token(
    hardening_client,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    client, _, _ = hardening_client
    token = _make_token()
    monkeypatch.setenv("SYNC_REMOTE_URL", "http://sync.local")
    monkeypatch.delenv("SYNC_API_PREFIX", raising=False)
    monkeypatch.setenv("API_VERSION", "2")

    sess_resp = client.post("/auth/session", json={"access_token": token})
    assert sess_resp.status_code == 200

    req = httpx.Request("POST", "http://sync.local/api/v2/sync/push")
    resp_401 = httpx.Response(
        401,
        json={"detail": "Authentication token has expired"},
        request=req,
    )
    http_err = httpx.HTTPStatusError(
        "Client error '401 Unauthorized'",
        request=req,
        response=resp_401,
    )

    with (
        caplog.at_level(logging.WARNING),
        patch.object(SyncClient, "sync_now", side_effect=http_err),
    ):
        resp = client.post("/settings/sync/now", follow_redirects=False)

    assert resp.status_code == 303
    assert resp.headers["location"] == "/settings"
    assert token not in caplog.text

    settings_resp = client.get("/settings")
    assert settings_resp.status_code == 200
    assert "flash-alert" in settings_resp.text
    assert "HTTP 401" in settings_resp.text
    assert "Authentication token has expired" in settings_resp.text
    assert "no auth token" not in settings_resp.text
    assert token not in settings_resp.text

    # Flash message should be consumed after being rendered once
    settings_resp_again = client.get("/settings")
    assert settings_resp_again.status_code == 200
    assert "Authentication token has expired" not in settings_resp_again.text


def test_settings_sync_now_missing_token_logs_warning_and_flashes_hint(
    hardening_client,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    client, _, _ = hardening_client
    monkeypatch.setenv("SYNC_REMOTE_URL", "http://sync.local")
    monkeypatch.delenv("SYNC_API_PREFIX", raising=False)
    monkeypatch.setenv("API_VERSION", "2")

    # Browser session with user_id only (no access_token in session and no sb_access_token cookie)
    client.cookies.clear()
    client.cookies.set("session", _make_session_cookie({"user_id": str(TEST_USER_ID)}))

    req = httpx.Request("POST", "http://sync.local/api/v2/sync/push")
    resp_401 = httpx.Response(
        401,
        json={"detail": "Not authenticated. Bearer token or active session required."},
        request=req,
    )
    http_err = httpx.HTTPStatusError(
        "Client error '401 Unauthorized'",
        request=req,
        response=resp_401,
    )

    with (
        caplog.at_level(logging.WARNING),
        patch.object(SyncClient, "sync_now", side_effect=http_err),
    ):
        resp = client.post("/settings/sync/now", follow_redirects=False)

    assert resp.status_code == 303
    assert resp.headers["location"] == "/settings"
    assert "has_token=False" in caplog.text

    settings_resp = client.get("/settings")
    assert settings_resp.status_code == 200
    assert "flash-alert" in settings_resp.text
    assert "HTTP 401" in settings_resp.text
    assert "Not authenticated. Bearer token or active session required." in settings_resp.text
    assert "no auth token" in settings_resp.text


def test_http_sync_transport_push_without_token_logs_non_sensitive_warning(
    caplog: pytest.LogCaptureFixture,
):
    mock_client = MagicMock()
    mock_resp = MagicMock()
    mock_resp.raise_for_status.return_value = None
    mock_resp.json.return_value = {"results": [], "server_time": "2026-01-01T00:00:00Z"}
    mock_client.post.return_value = mock_resp

    transport_no_token = HttpSyncTransport(
        base_url="http://sync.local",
        auth_token=None,
        http_client=mock_client,
        api_prefix="/api/v2/sync",
    )
    with caplog.at_level(logging.WARNING):
        transport_no_token.push(SyncPushRequest(client_id="c1", ops=[]))

    assert "has_token=False" in caplog.text

    caplog.clear()
    secret_token = _make_token()
    transport_with_token = HttpSyncTransport(
        base_url="http://sync.local",
        auth_token=secret_token,
        http_client=mock_client,
        api_prefix="/api/v2/sync",
    )
    with caplog.at_level(logging.WARNING):
        transport_with_token.push(SyncPushRequest(client_id="c1", ops=[]))

    assert "has_token=False" not in caplog.text
    assert secret_token not in caplog.text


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
        ("POST", "/api/v2/sync/push"),
        ("GET", "/api/v2/sync/pull"),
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


def test_lifespan_registers_and_unregisters_sync_hooks():
    """Lifespan startup registers sync hooks on sqlmodel.Session and shutdown unregisters them."""
    unregister_sync_hooks(SQLModelSession)
    assert not event.contains(SQLModelSession, "before_flush", _before_flush)
    assert not event.contains(SQLModelSession, "after_flush", _after_flush)
    assert not event.contains(SQLModelSession, "after_commit", _after_commit)

    with TestClient(app):
        assert event.contains(SQLModelSession, "before_flush", _before_flush)
        assert event.contains(SQLModelSession, "after_flush", _after_flush)
        assert event.contains(SQLModelSession, "after_commit", _after_commit)

        # Confirm get_session() and session_scope() yield Session instances covered by registration
        with session_scope() as scoped_sess:
            assert isinstance(scoped_sess, SQLModelSession)

        gen_engine = engine_get_session()
        try:
            assert isinstance(next(gen_engine), SQLModelSession)
        finally:
            gen_engine.close()

        gen_deps = get_session()
        try:
            assert isinstance(next(gen_deps), SQLModelSession)
        finally:
            gen_deps.close()

    assert not event.contains(SQLModelSession, "before_flush", _before_flush)
    assert not event.contains(SQLModelSession, "after_flush", _after_flush)
    assert not event.contains(SQLModelSession, "after_commit", _after_commit)
