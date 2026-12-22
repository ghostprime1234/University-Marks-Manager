"""FastAPI routers for delta sync (/api/v2/sync/*, /sync/*) and local device controls (/local/*)."""
from __future__ import annotations

import logging
import os
from pathlib import Path
import tempfile
from typing import Any, Optional
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlmodel import Session
from starlette.background import BackgroundTask

from src.core.auth import extract_token_from_request, get_current_user_id, get_optional_user_id
from src.core.services.sync_client import (
    HttpSyncTransport,
    PrePushGuard,
    PureLocalModeError,
    SyncClient,
    resolve_sync_api_prefix,
)
from src.core.services.sync_schema import (
    SyncPullResponse,
    SyncPushRequest,
    SyncPushResponse,
    create_sqlite_snapshot,
)
from src.core.services.sync_server import SyncServerService
from src.presentation.api.deps import get_session

logger = logging.getLogger(__name__)

sync_router = APIRouter()
local_router = APIRouter(dependencies=[Depends(get_current_user_id)])


class PureLocalToggleRequest(BaseModel):
    """Payload to enable or disable Pure Local mode."""

    enabled: bool


def _assert_not_pure_local(session: Session) -> None:
    try:
        PrePushGuard.assert_sync_allowed(session)
    except PureLocalModeError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc


def _cleanup_file(path: Path) -> None:
    try:
        if path.exists():
            path.unlink()
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Delta Sync Endpoints (/api/v2/sync/* and /sync/* aliases)
# ---------------------------------------------------------------------------


@sync_router.post("/push", response_model=SyncPushResponse)
def sync_push(
    payload: SyncPushRequest,
    user_id: uuid.UUID = Depends(get_current_user_id),
    session: Session = Depends(get_session),
) -> SyncPushResponse:
    """Apply a batch of client outbox operations with idempotency and LWW."""
    _assert_not_pure_local(session)
    service = SyncServerService(session)
    return service.push(user_id=user_id, request=payload)


@sync_router.get("/pull", response_model=SyncPullResponse)
def sync_pull(
    since: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=500),
    exclude_client_id: Optional[str] = Query(default=None),
    unacked_op_ids: Optional[list[str]] = Query(default=None),
    acked_op_ids: Optional[list[str]] = Query(default=None),
    user_id: uuid.UUID = Depends(get_current_user_id),
    session: Session = Depends(get_session),
) -> SyncPullResponse:
    """Fetch ordered delta changes after ``since`` cursor."""
    _assert_not_pure_local(session)
    service = SyncServerService(session)
    return service.pull(
        user_id=user_id,
        since_seq=since,
        limit=limit,
        exclude_client_id=exclude_client_id,
        unacked_op_ids=set(unacked_op_ids) if unacked_op_ids else None,
        acked_op_ids=set(acked_op_ids) if acked_op_ids is not None else None,
    )


@sync_router.get("/status")
def sync_status(
    user_id: Optional[uuid.UUID] = Depends(get_optional_user_id),
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Return combined local sync state and server cursor status."""
    local_state = SyncClient(session).get_status()
    server_state = SyncServerService(session).get_server_status(user_id=user_id)
    return {**local_state, **server_state}


# ---------------------------------------------------------------------------
# Local Device Control Endpoints (/local/*)
# ---------------------------------------------------------------------------


@local_router.get("/status")
def local_status(session: Session = Depends(get_session)) -> dict[str, Any]:
    """Return local node sync metadata, outbox counts, and Pure Local status."""
    return SyncClient(session).get_status()


@local_router.post("/pure-local")
def local_set_pure_local(
    body: PureLocalToggleRequest,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Enable or disable Pure Local mode on this device."""
    return SyncClient(session).set_pure_local(body.enabled)


@local_router.post("/sync-now")
def local_sync_now(
    request: Request,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Trigger an immediate push+pull sync cycle against SYNC_REMOTE_URL.

    Returns HTTP 409 Conflict if Pure Local mode is enabled.
    """
    _assert_not_pure_local(session)
    remote_url = os.getenv("SYNC_REMOTE_URL", "").strip()
    client = SyncClient(session)

    if not remote_url:
        return {
            "status": "idle",
            "message": "SYNC_REMOTE_URL is not configured; local state is ready.",
            **client.get_status(),
        }

    token = extract_token_from_request(request)
    has_token = bool(token)
    if not has_token:
        logger.warning("Local sync-now triggered without auth token (has_token=%s)", has_token)
    client.transport = HttpSyncTransport(
        base_url=remote_url,
        auth_token=token,
        api_prefix=resolve_sync_api_prefix(),
    )
    try:
        result = client.sync_now()
    except PureLocalModeError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Remote sync failed: {exc}",
        ) from exc

    return {"status": "synced", **result}


@local_router.get("/snapshot")
def local_sqlite_snapshot(session: Session = Depends(get_session)) -> FileResponse:
    """Download an atomic SQLite .db snapshot (when running against a file-backed SQLite DB)."""
    bind = session.get_bind()
    url = getattr(bind, "url", None)
    if url is None or url.get_backend_name() != "sqlite" or not url.database or url.database == ":memory:":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Atomic SQLite snapshot is only available for file-backed SQLite databases. Use /api/v2/export for JSON export.",
        )

    src_path = Path(url.database)
    if not src_path.exists():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Local SQLite database file not found.",
        )

    tmp_dir = Path(tempfile.gettempdir())
    dest_path = tmp_dir / f"marks_snapshot_{uuid.uuid4().hex}.db"
    create_sqlite_snapshot(src_path, dest_path, method="vacuum_into")
    return FileResponse(
        path=str(dest_path),
        filename="marks_manager_snapshot.db",
        media_type="application/octet-stream",
        background=BackgroundTask(_cleanup_file, dest_path),
    )


__all__ = ["sync_router", "local_router"]
