"""Server-side sync service coordinating push, pull, and sync status."""
from __future__ import annotations

from typing import Any, Optional
import uuid

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from src.core.services.sync_hooks import (
    apply_sync_push_batch,
    pull_changes,
)
from src.core.services.sync_schema import (
    SyncPullResponse,
    SyncPushRequest,
    SyncPushResponse,
)
from src.infrastructure.db.models import ChangeLog, ProcessedOp, utcnow


class SyncServerService:
    """High-level server service for delta sync push, pull, and cursor inspection."""

    def __init__(self, session: Session):
        self.session = session

    def push(self, user_id: uuid.UUID, request: SyncPushRequest) -> SyncPushResponse:
        """Apply a batch of client operations idempotently with LWW and deferred recalculation."""
        return apply_sync_push_batch(self.session, user_id=user_id, request=request)

    def pull(
        self,
        user_id: uuid.UUID,
        *,
        since_seq: int = 0,
        limit: int = 100,
        exclude_client_id: Optional[str] = None,
        unacked_op_ids: Optional[set[str]] = None,
        acked_op_ids: Optional[set[str]] = None,
    ) -> SyncPullResponse:
        """Fetch ordered delta changes for a user after ``since_seq``."""
        clamped_limit = max(1, min(limit, 500))
        return pull_changes(
            self.session,
            user_id=user_id,
            since_seq=since_seq,
            limit=clamped_limit,
            exclude_client_id=exclude_client_id,
            unacked_op_ids=unacked_op_ids,
            acked_op_ids=acked_op_ids,
        )

    def get_server_status(self, user_id: Optional[uuid.UUID] = None) -> dict[str, Any]:
        """Return server-side change_log cursor and processed_ops count."""
        cl_stmt = select(func.max(ChangeLog.seq))
        proc_stmt = select(func.count(ProcessedOp.op_id))
        if user_id is not None:
            cl_stmt = cl_stmt.where(or_(ChangeLog.user_id == user_id, ChangeLog.user_id.is_(None)))
            proc_stmt = proc_stmt.where(ProcessedOp.user_id == user_id)

        latest_seq = self.session.execute(cl_stmt).scalar_one_or_none() or 0
        processed_count = self.session.execute(proc_stmt).scalar_one_or_none() or 0
        return {
            "server_cursor": int(latest_seq),
            "processed_ops_count": int(processed_count),
            "server_time": utcnow().isoformat(),
        }


__all__ = ["SyncServerService"]
