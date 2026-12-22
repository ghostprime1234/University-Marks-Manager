"""Client-side sync engine, PrePushGuard (PureLocalModeError), and remote transport."""
from __future__ import annotations

import json
import logging
import os
from typing import Any, Optional, Protocol
import uuid

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from src.app.version import DEFAULT_API_VERSION
from src.core.services.sync_hooks import (
    build_client_pull_args,
    flush_deferred_recalculations,
    get_sync_meta,
    is_pure_local_mode,
    set_pure_local_mode,
    set_sync_meta,
    soft_delete_entity,
    suppress_sync_hooks,
)
from src.core.services.sync_schema import (
    ChangeLogEntryOut,
    MissingParentError,
    SyncError,
    SyncOperationIn,
    SyncPullResponse,
    SyncPushRequest,
    SyncPushResponse,
    ensure_utc,
    find_by_natural_key,
    get_entity_spec,
    resolve_payload_fields,
)
from src.infrastructure.db.models import (
    Assignment,
    Examination,
    Outbox,
    Subject,
    SubjectRule,
    SyncFieldsMixin,
    utcnow,
)

logger = logging.getLogger(__name__)

_GRADE_AFFECTING_MODELS = (Assignment, Examination, SubjectRule)


class PureLocalModeError(SyncError):
    """Raised when a network sync push/pull is attempted while Pure Local mode is enabled."""


class PrePushGuard:
    """Guard enforcing Pure Local mode before any push/pull/sync network operation."""

    @staticmethod
    def assert_sync_allowed(session: Session) -> None:
        """Raise PureLocalModeError if Pure Local mode is enabled on this node."""
        if is_pure_local_mode(session):
            raise PureLocalModeError(
                "Sync is blocked because Pure Local mode is enabled on this device."
            )

    @staticmethod
    def check_outbox_batch(session: Session, batch: list[Outbox]) -> None:
        """Validate Pure Local guard before pushing a batch of outbox operations."""
        PrePushGuard.assert_sync_allowed(session)


class SyncTransport(Protocol):
    """Transport abstraction for sending push/pull requests to a remote sync server."""

    def push(self, request: SyncPushRequest) -> SyncPushResponse:
        ...

    def pull(
        self,
        *,
        since_seq: int,
        limit: int,
        exclude_client_id: Optional[str] = None,
        unacked_op_ids: Optional[set[str]] = None,
    ) -> SyncPullResponse:
        ...


def resolve_sync_api_prefix() -> str:
    """Resolve the remote sync API prefix from SYNC_API_PREFIX or API_VERSION.

    Defaults to ``/api/v2/sync`` when neither env var is set, matching the
    app's mounted sync router prefix (e.g. ``API_VERSION=2`` -> ``/api/v2/sync``).
    """
    explicit = os.getenv("SYNC_API_PREFIX", "").strip()
    if explicit:
        normalized = explicit if explicit.startswith("/") else f"/{explicit}"
        return normalized.rstrip("/") or "/api/v2/sync"

    raw_version = os.getenv("API_VERSION", DEFAULT_API_VERSION).strip().strip("/")
    if not raw_version:
        return f"/api/{DEFAULT_API_VERSION}/sync"
    version_segment = f"v{raw_version}" if raw_version.isdigit() else raw_version
    return f"/api/{version_segment}/sync"


class HttpSyncTransport:
    """HTTP transport backed by httpx.Client or FastAPI TestClient."""

    def __init__(
        self,
        base_url: str = "",
        *,
        auth_token: Optional[str] = None,
        http_client: Optional[Any] = None,
        api_prefix: str = f"/api/{DEFAULT_API_VERSION}/sync",
        timeout: float = 30.0,
    ):
        self.base_url = base_url.rstrip("/")
        self.auth_token = auth_token
        self.api_prefix = api_prefix.rstrip("/")
        self._external_client = http_client
        self._timeout = timeout

    def _headers(self) -> dict[str, str]:
        headers: dict[str, str] = {"Accept": "application/json"}
        if self.auth_token:
            headers["Authorization"] = f"Bearer {self.auth_token}"
        return headers

    def _url(self, suffix: str) -> str:
        path = f"{self.api_prefix}{suffix}"
        if self.base_url:
            return f"{self.base_url}{path}"
        return path

    def push(self, request: SyncPushRequest) -> SyncPushResponse:
        if not self.auth_token:
            logger.warning("Sync push attempted without auth token (has_token=%s)", False)
        payload = request.model_dump(mode="json")
        if self._external_client is not None:
            resp = self._external_client.post(
                self._url("/push"),
                json=payload,
                headers=self._headers(),
            )
        else:
            with httpx.Client(timeout=self._timeout) as client:
                resp = client.post(
                    self._url("/push"),
                    json=payload,
                    headers=self._headers(),
                )
        resp.raise_for_status()
        return SyncPushResponse.model_validate(resp.json())

    def pull(
        self,
        *,
        since_seq: int,
        limit: int,
        exclude_client_id: Optional[str] = None,
        unacked_op_ids: Optional[set[str]] = None,
    ) -> SyncPullResponse:
        params: list[tuple[str, Any]] = [("since", since_seq), ("limit", limit)]
        if exclude_client_id:
            params.append(("exclude_client_id", exclude_client_id))
        if unacked_op_ids:
            for op_id in sorted(unacked_op_ids):
                params.append(("unacked_op_ids", op_id))

        if self._external_client is not None:
            resp = self._external_client.get(
                self._url("/pull"),
                params=params,
                headers=self._headers(),
            )
        else:
            with httpx.Client(timeout=self._timeout) as client:
                resp = client.get(
                    self._url("/pull"),
                    params=params,
                    headers=self._headers(),
                )
        resp.raise_for_status()
        return SyncPullResponse.model_validate(resp.json())


class SyncClient:
    """Client-side outbox pusher, delta puller, and local sync metadata manager."""

    def __init__(
        self,
        session: Session,
        *,
        transport: Optional[SyncTransport] = None,
        client_id: Optional[str] = None,
    ):
        self.session = session
        self.transport = transport
        self._explicit_client_id = client_id

    def get_or_create_client_id(self) -> str:
        """Return the persistent client_id for this local node, creating one if absent."""
        if self._explicit_client_id:
            set_sync_meta(self.session, "client_id", self._explicit_client_id)
            self.session.commit()
            return self._explicit_client_id

        existing = get_sync_meta(self.session, "client_id")
        if existing:
            return existing

        new_id = str(uuid.uuid4())
        set_sync_meta(self.session, "client_id", new_id)
        self.session.commit()
        return new_id

    def get_last_pull_cursor(self) -> int:
        raw = get_sync_meta(self.session, "last_pull_cursor", "0")
        try:
            return int(raw or "0")
        except ValueError:
            return 0

    def get_status(self) -> dict[str, Any]:
        """Return local sync metadata and outbox queue counts."""
        pending_count = (
            self.session.execute(
                select(func.count(Outbox.id)).where(Outbox.status == "pending")
            ).scalar_one_or_none()
            or 0
        )
        failed_count = (
            self.session.execute(
                select(func.count(Outbox.id)).where(Outbox.status == "failed")
            ).scalar_one_or_none()
            or 0
        )
        return {
            "pure_local_mode": is_pure_local_mode(self.session),
            "client_id": self.get_or_create_client_id(),
            "pending_outbox_count": int(pending_count),
            "failed_outbox_count": int(failed_count),
            "last_pull_cursor": self.get_last_pull_cursor(),
            "last_sync_at": get_sync_meta(self.session, "last_sync_at"),
        }

    def set_pure_local(self, enabled: bool) -> dict[str, Any]:
        """Enable or disable Pure Local mode and return updated local status."""
        set_pure_local_mode(self.session, enabled)
        self.session.commit()
        return self.get_status()

    def push_pending(self, *, batch_size: int = 100) -> SyncPushResponse:
        """Push pending/failed outbox entries to the remote server.

        Enforces ``PrePushGuard`` first (raises ``PureLocalModeError`` if Pure Local
        mode is enabled).
        """
        PrePushGuard.assert_sync_allowed(self.session)
        if self.transport is None:
            raise SyncError("No SyncTransport configured for push_pending()")

        client_id = self.get_or_create_client_id()
        rows = list(
            self.session.execute(
                select(Outbox)
                .where(Outbox.status.in_(["pending", "failed"]))
                .order_by(Outbox.id.asc())
                .limit(batch_size)
            ).scalars().all()
        )
        PrePushGuard.check_outbox_batch(self.session, rows)

        if not rows:
            return SyncPushResponse(results=[], server_time=utcnow())

        ops = [
            SyncOperationIn(
                op_id=row.op_id,
                entity_type=row.entity_type,
                entity_sync_id=row.entity_sync_id,
                operation=row.operation,  # type: ignore[arg-type]
                payload=json.loads(row.payload_json or "{}"),
                updated_at=ensure_utc(row.client_updated_at),
            )
            for row in rows
        ]
        req = SyncPushRequest(client_id=client_id, ops=ops)
        resp = self.transport.push(req)

        by_op_id = {r.op_id: r for r in resp.results}
        with suppress_sync_hooks(self.session):
            for row in rows:
                row.attempts = (row.attempts or 0) + 1
                res = by_op_id.get(row.op_id)
                if res is None:
                    # Partial ack: leave row pending so next pull won't hide it
                    continue
                if res.status in ("applied", "duplicate", "ignored_stale"):
                    row.status = "acked"
                    row.last_error = None
                else:
                    row.status = "failed"
                    row.last_error = res.error or "Unknown server sync error"
                self.session.add(row)
            self.session.commit()

        return resp

    def _apply_pulled_entry(
        self,
        entry: ChangeLogEntryOut,
        *,
        dirty_subject_ids: set[int],
        deleted_subject_ids: set[int],
    ) -> bool:
        """Apply a single pulled ChangeLogEntryOut locally with LWW & safe tombstone rules."""
        spec = get_entity_spec(entry.entity_type)
        model = spec.model
        incoming_updated = ensure_utc(entry.updated_at)

        existing: Optional[SyncFieldsMixin] = self.session.execute(
            select(model).where(model.sync_id == entry.entity_sync_id)
        ).scalars().first()

        if entry.operation == "delete":
            if existing is None:
                return False
            if incoming_updated < ensure_utc(existing.updated_at):
                return False
            soft_delete_entity(
                self.session,
                existing,
                deleted_at=entry.deleted_at or incoming_updated,
            )
            existing.sync_state = "synced"
            if isinstance(existing, Subject) and existing.id is not None:
                deleted_subject_ids.add(existing.id)
            elif isinstance(existing, _GRADE_AFFECTING_MODELS) and getattr(existing, "subject_id", None) is not None:
                dirty_subject_ids.add(existing.subject_id)
            return True

        # Upsert
        try:
            resolved_fields = resolve_payload_fields(self.session, spec, entry.payload)
        except MissingParentError as exc:
            logger.warning("Skipping pulled %s (%s): %s", entry.entity_type, entry.entity_sync_id, exc)
            return False

        matched_by_natural_key = False
        if existing is None:
            existing = find_by_natural_key(self.session, spec, resolved_fields)
            if existing is not None:
                matched_by_natural_key = True

        if existing is not None:
            if existing.deleted_at is not None:
                existing_deleted = ensure_utc(existing.deleted_at)
                if incoming_updated <= existing_deleted:
                    return False
                old_sync_id = existing.sync_id
                existing.deleted_at = None
                if matched_by_natural_key and existing.sync_id != entry.entity_sync_id:
                    existing.sync_id = entry.entity_sync_id
                logger.info(
                    "Client revived soft-deleted %s tombstone (old_sync_id=%s, new_sync_id=%s)",
                    entry.entity_type,
                    old_sync_id,
                    existing.sync_id,
                )
            elif incoming_updated < ensure_utc(existing.updated_at):
                return False

            for field_name, val in resolved_fields.items():
                setattr(existing, field_name, val)
            existing.updated_at = incoming_updated
            existing.sync_state = "synced"
            self.session.add(existing)
            target_obj = existing
        else:
            target_obj = model(
                sync_id=entry.entity_sync_id,
                updated_at=incoming_updated,
                deleted_at=None,
                sync_state="synced",
                **resolved_fields,
            )
            self.session.add(target_obj)

        self.session.flush()
        if isinstance(target_obj, _GRADE_AFFECTING_MODELS) and getattr(target_obj, "subject_id", None) is not None:
            dirty_subject_ids.add(target_obj.subject_id)
        return True

    def pull_and_apply(self, *, limit: int = 100, max_pages: int = 50) -> dict[str, Any]:
        """Pull all pending deltas from the server and apply them locally."""
        PrePushGuard.assert_sync_allowed(self.session)
        if self.transport is None:
            raise SyncError("No SyncTransport configured for pull_and_apply()")

        client_id = self.get_or_create_client_id()
        cursor = self.get_last_pull_cursor()
        pull_filter = build_client_pull_args(self.session, client_id)

        total_pulled = 0
        total_applied = 0
        dirty_subject_ids: set[int] = set()
        deleted_subject_ids: set[int] = set()

        for _ in range(max_pages):
            resp = self.transport.pull(
                since_seq=cursor,
                limit=limit,
                exclude_client_id=pull_filter["exclude_client_id"],
                unacked_op_ids=pull_filter["unacked_op_ids"],
            )
            total_pulled += len(resp.changes)

            with suppress_sync_hooks(self.session):
                for entry in resp.changes:
                    if self._apply_pulled_entry(
                        entry,
                        dirty_subject_ids=dirty_subject_ids,
                        deleted_subject_ids=deleted_subject_ids,
                    ):
                        total_applied += 1

                if resp.next_cursor > cursor:
                    cursor = resp.next_cursor
                    set_sync_meta(self.session, "last_pull_cursor", str(cursor))
                self.session.commit()

            if not resp.has_more:
                break

        self.session.info["_sync_dirty_subject_ids"] = dirty_subject_ids
        self.session.info["_sync_deleted_subject_ids"] = deleted_subject_ids
        flush_deferred_recalculations(self.session)

        return {
            "pulled": total_pulled,
            "applied": total_applied,
            "next_cursor": cursor,
        }

    def sync_now(self, *, batch_size: int = 100, pull_limit: int = 100) -> dict[str, Any]:
        """Execute a full push-then-pull sync cycle."""
        PrePushGuard.assert_sync_allowed(self.session)
        push_resp = self.push_pending(batch_size=batch_size)
        pull_summary = self.pull_and_apply(limit=pull_limit)

        now_iso = utcnow().isoformat()
        with suppress_sync_hooks(self.session):
            set_sync_meta(self.session, "last_sync_at", now_iso)
            self.session.commit()

        acked = sum(1 for r in push_resp.results if r.status in ("applied", "duplicate", "ignored_stale"))
        failed = sum(1 for r in push_resp.results if r.status == "error")
        return {
            "pushed": len(push_resp.results),
            "acked": acked,
            "failed": failed,
            "pulled": pull_summary["pulled"],
            "applied": pull_summary["applied"],
            "next_cursor": pull_summary["next_cursor"],
            "last_sync_at": now_iso,
        }


__all__ = [
    "PureLocalModeError",
    "PrePushGuard",
    "SyncTransport",
    "resolve_sync_api_prefix",
    "HttpSyncTransport",
    "SyncClient",
]
