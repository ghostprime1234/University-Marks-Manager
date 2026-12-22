"""SQLAlchemy sync outbox hooks, deferred recalculation, and LWW push/pull apply engine."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
import json
import logging
from typing import Any, Generator, Iterable, Optional
import uuid

from sqlalchemy import delete, event, inspect as sa_inspect, or_, select
from sqlalchemy.orm import Session

from src.core.services.grade_calculator import GradeCalculator
from src.core.services.sync_schema import (
    ChangeLogEntryOut,
    ENTITY_SPECS,
    MODEL_TO_ENTITY_TYPE,
    MissingParentError,
    SyncOpResult,
    SyncOperationIn,
    SyncPullResponse,
    SyncPushRequest,
    SyncPushResponse,
    ensure_utc,
    find_by_natural_key,
    get_entity_spec,
    resolve_payload_fields,
    serialize_entity_json,
)
from src.infrastructure.db.models import (
    Assignment,
    ChangeLog,
    Examination,
    Outbox,
    ProcessedOp,
    Subject,
    SubjectRule,
    SyncFieldsMixin,
    SyncMeta,
    utcnow,
)

logger = logging.getLogger(__name__)

_SUPPRESS_SYNC_HOOKS: ContextVar[bool] = ContextVar("_SUPPRESS_SYNC_HOOKS", default=False)
_BOOKKEEPING_ATTRS = frozenset({"sync_id", "updated_at", "sync_state"})
_GRADE_AFFECTING_MODELS = (Assignment, Examination, SubjectRule)

# Track targets where listeners are already attached to keep registration idempotent.
_REGISTERED_TARGETS: set[int] = set()


@contextmanager
def suppress_sync_hooks(session: Optional[Session] = None) -> Generator[None, None, None]:
    """Temporarily suppress outbox recording and deferred recalculation hooks.

    Used when applying pulled server deltas or running internal derived-field
    updates (such as deferred GradeCalculator.sync_subject_total commits).
    """
    token = _SUPPRESS_SYNC_HOOKS.set(True)
    prev_flag = None
    if session is not None:
        prev_flag = session.info.get("suppress_sync_hooks", False)
        session.info["suppress_sync_hooks"] = True
    try:
        yield
    finally:
        _SUPPRESS_SYNC_HOOKS.reset(token)
        if session is not None:
            session.info["suppress_sync_hooks"] = bool(prev_flag)


def _hooks_suppressed(session: Session) -> bool:
    return bool(_SUPPRESS_SYNC_HOOKS.get() or session.info.get("suppress_sync_hooks", False))


def get_sync_meta(session: Session, key: str, default: Optional[str] = None) -> Optional[str]:
    """Read a key from the local sync_meta table."""
    row = session.get(SyncMeta, key)
    return row.value if row is not None else default


def set_sync_meta(session: Session, key: str, value: str) -> SyncMeta:
    """Upsert a key in the local sync_meta table."""
    now = utcnow()
    row = session.get(SyncMeta, key)
    if row is None:
        row = SyncMeta(key=key, value=value, updated_at=now)
        session.add(row)
    else:
        row.value = value
        row.updated_at = now
    return row


def is_pure_local_mode(session: Session) -> bool:
    """Return True if the local client is configured for pure local (non-syncing) mode."""
    val = get_sync_meta(session, "pure_local_mode", "false")
    return (val or "").strip().lower() in ("1", "true", "yes", "on")


def set_pure_local_mode(session: Session, enabled: bool) -> None:
    """Toggle pure_local_mode in sync_meta."""
    set_sync_meta(session, "pure_local_mode", "true" if enabled else "false")


def _collect_cascade_children(session: Session, obj: SyncFieldsMixin) -> list[SyncFieldsMixin]:
    """Recursively collect all child ORM rows belonging to ``obj``."""
    entity_type = MODEL_TO_ENTITY_TYPE.get(type(obj))
    if entity_type is None or getattr(obj, "id", None) is None:
        return []
    spec = ENTITY_SPECS[entity_type]
    collected: list[SyncFieldsMixin] = []
    seen_keys: set[tuple[type, Any]] = set()

    for child_type, fk_col in spec.cascade_children:
        child_model = ENTITY_SPECS[child_type].model
        col_attr = getattr(child_model, fk_col)
        children = session.execute(select(child_model).where(col_attr == obj.id)).scalars().all()
        for child in children:
            key = (type(child), getattr(child, "id", id(child)))
            if key in seen_keys:
                continue
            seen_keys.add(key)
            collected.append(child)
            collected.extend(_collect_cascade_children(session, child))
    return collected


def _prune_pending_outbox(session: Session, sync_ids: Iterable[str]) -> int:
    """Delete pending outbox rows for the given entity sync_ids to prevent orphans."""
    id_list = [sid for sid in sync_ids if sid]
    if not id_list:
        return 0
    result = session.execute(
        delete(Outbox).where(
            Outbox.entity_sync_id.in_(id_list),
            Outbox.status == "pending",
        )
    )
    # Also remove any newly-added pending Outbox objects not yet flushed
    id_set = set(id_list)
    for pending in list(session.new):
        if isinstance(pending, Outbox) and pending.status == "pending" and pending.entity_sync_id in id_set:
            session.expunge(pending)
    return int(result.rowcount or 0)


def soft_delete_entity(
    session: Session,
    obj: SyncFieldsMixin,
    *,
    deleted_at: Optional[datetime] = None,
) -> list[SyncFieldsMixin]:
    """Soft-delete ``obj`` and cascade soft-delete to its child entities.

    Sets ``deleted_at`` and ``updated_at`` (normalized to UTC) on the entity
    and all active descendants, and returns the list of all soft-deleted rows.
    """
    ts = ensure_utc(deleted_at) if deleted_at is not None else utcnow()
    affected: list[SyncFieldsMixin] = [obj]

    children = _collect_cascade_children(session, obj)
    for child in children:
        if child.deleted_at is None:
            child.deleted_at = ts
            child.updated_at = ts
            session.add(child)
            affected.append(child)

    obj.deleted_at = ts
    obj.updated_at = ts
    session.add(obj)

    if isinstance(obj, Subject) and obj.id is not None:
        deleted_sids: set[int] = session.info.setdefault("_sync_deleted_subject_ids", set())
        deleted_sids.add(obj.id)

    return affected


def _has_meaningful_change(obj: SyncFieldsMixin) -> bool:
    """Return True if at least one non-bookkeeping column on ``obj`` changed."""
    state = sa_inspect(obj)
    for attr in state.attrs:
        if attr.key in _BOOKKEEPING_ATTRS:
            continue
        if attr.history.has_changes():
            return True
    return False


def _is_newly_soft_deleted(obj: SyncFieldsMixin) -> bool:
    """Return True if ``obj.deleted_at`` transitioned from None to a timestamp."""
    if obj.deleted_at is None:
        return False
    state = sa_inspect(obj)
    hist = state.attrs.deleted_at.history
    return bool(hist.has_changes() and (not hist.deleted or hist.deleted[0] is None))


def _before_flush(session: Session, flush_context: Any, instances: Any) -> None:
    """SQLAlchemy before_flush listener: stamp sync metadata, record outbox, track recalculations."""
    if _hooks_suppressed(session):
        return

    now = utcnow()
    pure_local = is_pure_local_mode(session)

    dirty_subject_ids: set[int] = session.info.setdefault("_sync_dirty_subject_ids", set())
    deleted_subject_ids: set[int] = session.info.setdefault("_sync_deleted_subject_ids", set())
    pending_grade_objs: list[Any] = session.info.setdefault("_sync_pending_grade_objs", [])

    # 1. Identify any subjects being deleted (hard-deleted or newly soft-deleted) in this flush.
    cascade_suppressed_sync_ids: set[str] = set()
    hard_deleted_synced: list[SyncFieldsMixin] = []

    for obj in list(session.deleted):
        if not isinstance(obj, SyncFieldsMixin):
            continue
        hard_deleted_synced.append(obj)
        if isinstance(obj, Subject) and obj.id is not None:
            deleted_subject_ids.add(obj.id)
            for child in _collect_cascade_children(session, obj):
                if child.sync_id:
                    cascade_suppressed_sync_ids.add(child.sync_id)
        elif isinstance(obj, _GRADE_AFFECTING_MODELS) and getattr(obj, "subject_id", None) is not None:
            dirty_subject_ids.add(obj.subject_id)

    for obj in list(session.dirty):
        if not isinstance(obj, SyncFieldsMixin):
            continue
        if isinstance(obj, Subject) and _is_newly_soft_deleted(obj):
            if obj.id is not None:
                deleted_subject_ids.add(obj.id)
            for child in _collect_cascade_children(session, obj):
                if child.sync_id:
                    cascade_suppressed_sync_ids.add(child.sync_id)

    # 2. Prune pending outbox rows for deleted entities and cascade-deleted children
    #    so no orphaned outbox rows remain pointing at a deleted Subject.
    if not pure_local and cascade_suppressed_sync_ids:
        _prune_pending_outbox(session, cascade_suppressed_sync_ids)

    # 3. Process newly inserted synced entities
    for obj in list(session.new):
        if not isinstance(obj, SyncFieldsMixin):
            continue
        entity_type = MODEL_TO_ENTITY_TYPE.get(type(obj))
        if entity_type is None:
            continue

        if not obj.sync_id:
            obj.sync_id = str(uuid.uuid4())
        obj.updated_at = ensure_utc(obj.updated_at) if obj.updated_at is not None else now
        if obj.deleted_at is not None:
            obj.deleted_at = ensure_utc(obj.deleted_at)

        if isinstance(obj, _GRADE_AFFECTING_MODELS):
            pending_grade_objs.append(obj)

        if not pure_local and obj.sync_id not in cascade_suppressed_sync_ids:
            obj.sync_state = "pending"
            op_name = "delete" if obj.deleted_at is not None else "upsert"
            session.add(
                Outbox(
                    op_id=str(uuid.uuid4()),
                    entity_type=entity_type,
                    entity_sync_id=obj.sync_id,
                    operation=op_name,
                    payload_json=serialize_entity_json(session, obj),
                    client_updated_at=obj.updated_at,
                    status="pending",
                    created_at=now,
                )
            )

    # 4. Process modified synced entities
    for obj in list(session.dirty):
        if not isinstance(obj, SyncFieldsMixin):
            continue
        entity_type = MODEL_TO_ENTITY_TYPE.get(type(obj))
        if entity_type is None:
            continue
        if not _has_meaningful_change(obj):
            continue

        if not obj.sync_id:
            obj.sync_id = str(uuid.uuid4())
        obj.updated_at = now
        if obj.deleted_at is not None:
            obj.deleted_at = ensure_utc(obj.deleted_at)

        if isinstance(obj, _GRADE_AFFECTING_MODELS):
            pending_grade_objs.append(obj)

        if pure_local:
            continue

        if obj.sync_id in cascade_suppressed_sync_ids:
            # Child of a subject being deleted in this flush: do not emit orphan outbox rows
            _prune_pending_outbox(session, [obj.sync_id])
            continue

        op_name = "delete" if obj.deleted_at is not None else "upsert"
        if op_name == "delete":
            _prune_pending_outbox(session, [obj.sync_id])

        obj.sync_state = "pending"
        session.add(
            Outbox(
                op_id=str(uuid.uuid4()),
                entity_type=entity_type,
                entity_sync_id=obj.sync_id,
                operation=op_name,
                payload_json=serialize_entity_json(session, obj),
                client_updated_at=obj.updated_at,
                status="pending",
                created_at=now,
            )
        )

    # 5. Process hard-deleted synced entities
    for obj in hard_deleted_synced:
        entity_type = MODEL_TO_ENTITY_TYPE.get(type(obj))
        if entity_type is None or pure_local:
            continue
        if not obj.sync_id:
            continue
        _prune_pending_outbox(session, [obj.sync_id])
        if obj.sync_id in cascade_suppressed_sync_ids:
            continue
        session.add(
            Outbox(
                op_id=str(uuid.uuid4()),
                entity_type=entity_type,
                entity_sync_id=obj.sync_id,
                operation="delete",
                payload_json="{}",
                client_updated_at=now,
                status="pending",
                created_at=now,
            )
        )


def _after_flush(session: Session, flush_context: Any) -> None:
    """Resolve subject_ids for newly flushed grade-affecting rows."""
    if _hooks_suppressed(session):
        return
    pending_grade_objs: list[Any] = session.info.pop("_sync_pending_grade_objs", [])
    if not pending_grade_objs:
        return
    dirty_subject_ids: set[int] = session.info.setdefault("_sync_dirty_subject_ids", set())
    for obj in pending_grade_objs:
        sid = getattr(obj, "subject_id", None)
        if sid is not None:
            dirty_subject_ids.add(sid)


def flush_deferred_recalculations(session: Session) -> list[int]:
    """Run deferred GradeCalculator.sync_subject_total() for dirty non-deleted subjects.

    Uses a short-lived Session on the same bind so this is safe to invoke from
    SQLAlchemy's ``after_commit`` hook (where the originating session's
    transaction is in ``COMMITTED`` state and cannot emit further SQL).

    Returns the list of subject_ids that were recalculated.
    """
    if session.info.get("_sync_in_recalc"):
        return []

    dirty_ids: set[int] = session.info.pop("_sync_dirty_subject_ids", set())
    deleted_ids: set[int] = session.info.pop("_sync_deleted_subject_ids", set())
    session.info.pop("_sync_pending_grade_objs", None)

    target_ids = sorted(dirty_ids - deleted_ids)
    if not target_ids:
        return []

    recalculated: list[int] = []
    session.info["_sync_in_recalc"] = True
    try:
        bind = session.get_bind()
        with suppress_sync_hooks():
            with Session(bind) as recalc_session:
                calc = GradeCalculator(recalc_session)
                for sid in target_ids:
                    subject = recalc_session.get(Subject, sid)
                    if subject is None or subject.deleted_at is not None:
                        continue
                    calc.sync_subject_total(sid)
                    recalculated.append(sid)
    finally:
        session.info["_sync_in_recalc"] = False
    return recalculated


def _after_commit(session: Session) -> None:
    """Trigger deferred subject total recalculation after the transaction commits."""
    if _hooks_suppressed(session) or session.info.get("_sync_in_recalc"):
        return
    flush_deferred_recalculations(session)


def _after_rollback(session: Session) -> None:
    """Clear deferred sync tracking state on rollback."""
    session.info.pop("_sync_dirty_subject_ids", None)
    session.info.pop("_sync_deleted_subject_ids", None)
    session.info.pop("_sync_pending_grade_objs", None)
    session.info["_sync_in_recalc"] = False


def register_sync_hooks(target: Any = Session) -> None:
    """Register SQLAlchemy sync event listeners on a Session class or instance (idempotent)."""
    target_id = id(target)
    if target_id in _REGISTERED_TARGETS:
        return
    if not isinstance(target, type) and any(
        id(cls) in _REGISTERED_TARGETS for cls in type(target).__mro__
    ):
        return
    event.listen(target, "before_flush", _before_flush)
    event.listen(target, "after_flush", _after_flush)
    event.listen(target, "after_commit", _after_commit)
    event.listen(target, "after_rollback", _after_rollback)
    _REGISTERED_TARGETS.add(target_id)


def unregister_sync_hooks(target: Any = Session) -> None:
    """Remove sync event listeners from a Session class or instance."""
    target_id = id(target)
    if target_id not in _REGISTERED_TARGETS:
        return
    event.remove(target, "before_flush", _before_flush)
    event.remove(target, "after_flush", _after_flush)
    event.remove(target, "after_commit", _after_commit)
    event.remove(target, "after_rollback", _after_rollback)
    _REGISTERED_TARGETS.discard(target_id)


# ---------------------------------------------------------------------------
# Server-side LWW Push Apply & Partial-Ack-Safe Pull Engine
# ---------------------------------------------------------------------------


def apply_sync_operation(
    session: Session,
    *,
    user_id: uuid.UUID,
    client_id: str,
    op: SyncOperationIn,
    dirty_subject_ids: Optional[set[int]] = None,
    deleted_subject_ids: Optional[set[int]] = None,
) -> SyncOpResult:
    """Apply a single client push operation with idempotency, LWW, and safe tombstone revival.

    Tightening rules enforced:
    1. Natural-key resurrection: a soft-deleted row matched by natural key (or sync_id)
       is ONLY resurrected when ``incoming.updated_at > existing.deleted_at`` strictly,
       and a log note is emitted when a tombstone is revived.
    2. UTC normalization & diagnostics: all timestamps are normalized to UTC and server
       ``received_at`` is recorded on both ``ProcessedOp`` and ``ChangeLog``.
    3. Deferred recalculation: records affected/deleted ``subject_id``s without calling
       ``GradeCalculator.sync_subject_total()`` inline.
    """
    received_at = utcnow()
    incoming_updated_at = ensure_utc(op.updated_at)

    # 1. Idempotency check via processed_ops
    existing_proc = session.get(ProcessedOp, op.op_id)
    if existing_proc is not None:
        return SyncOpResult(
            op_id=op.op_id,
            entity_type=op.entity_type,
            entity_sync_id=op.entity_sync_id,
            status="duplicate",
            change_seq=existing_proc.change_seq,
            received_at=ensure_utc(existing_proc.received_at),
        )

    spec = get_entity_spec(op.entity_type)
    model = spec.model

    # 2. Look up existing row by sync_id first
    existing: Optional[SyncFieldsMixin] = session.execute(
        select(model).where(model.sync_id == op.entity_sync_id)
    ).scalars().first()

    matched_by_natural_key = False
    resolved_fields: dict[str, Any] = {}

    if op.operation == "upsert":
        try:
            resolved_fields = resolve_payload_fields(session, spec, op.payload)
        except MissingParentError as exc:
            session.add(
                ProcessedOp(
                    op_id=op.op_id,
                    user_id=user_id,
                    client_id=client_id,
                    entity_type=op.entity_type,
                    entity_sync_id=op.entity_sync_id,
                    operation=op.operation,
                    status="error",
                    change_seq=None,
                    received_at=received_at,
                    processed_at=utcnow(),
                )
            )
            return SyncOpResult(
                op_id=op.op_id,
                entity_type=op.entity_type,
                entity_sync_id=op.entity_sync_id,
                status="error",
                received_at=received_at,
                error=str(exc),
            )

        if existing is None:
            existing = find_by_natural_key(session, spec, resolved_fields)
            if existing is not None:
                matched_by_natural_key = True

    revived_tombstone = False

    if op.operation == "delete":
        if existing is None:
            # Nothing to delete locally; still record processed_op + tombstone in change_log
            change_entry = ChangeLog(
                user_id=user_id,
                entity_type=op.entity_type,
                entity_sync_id=op.entity_sync_id,
                operation="delete",
                payload_json="{}",
                updated_at=incoming_updated_at,
                deleted_at=incoming_updated_at,
                origin_client_id=client_id,
                origin_op_id=op.op_id,
                received_at=received_at,
                created_at=utcnow(),
            )
            session.add(change_entry)
            session.flush()
            session.add(
                ProcessedOp(
                    op_id=op.op_id,
                    user_id=user_id,
                    client_id=client_id,
                    entity_type=op.entity_type,
                    entity_sync_id=op.entity_sync_id,
                    operation="delete",
                    status="applied",
                    change_seq=change_entry.seq,
                    received_at=received_at,
                    processed_at=utcnow(),
                )
            )
            return SyncOpResult(
                op_id=op.op_id,
                entity_type=op.entity_type,
                entity_sync_id=op.entity_sync_id,
                status="applied",
                change_seq=change_entry.seq,
                received_at=received_at,
            )

        existing_updated = ensure_utc(existing.updated_at)
        if incoming_updated_at < existing_updated:
            session.add(
                ProcessedOp(
                    op_id=op.op_id,
                    user_id=user_id,
                    client_id=client_id,
                    entity_type=op.entity_type,
                    entity_sync_id=op.entity_sync_id,
                    operation="delete",
                    status="ignored_stale",
                    change_seq=None,
                    received_at=received_at,
                    processed_at=utcnow(),
                )
            )
            return SyncOpResult(
                op_id=op.op_id,
                entity_type=op.entity_type,
                entity_sync_id=op.entity_sync_id,
                status="ignored_stale",
                received_at=received_at,
            )

        soft_delete_entity(session, existing, deleted_at=incoming_updated_at)
        existing.sync_state = "synced"
        if isinstance(existing, Subject) and existing.id is not None and deleted_subject_ids is not None:
            deleted_subject_ids.add(existing.id)
        elif isinstance(existing, _GRADE_AFFECTING_MODELS) and getattr(existing, "subject_id", None) is not None and dirty_subject_ids is not None:
            dirty_subject_ids.add(existing.subject_id)

        change_entry = ChangeLog(
            user_id=user_id,
            entity_type=op.entity_type,
            entity_sync_id=existing.sync_id,
            operation="delete",
            payload_json="{}",
            updated_at=incoming_updated_at,
            deleted_at=incoming_updated_at,
            origin_client_id=client_id,
            origin_op_id=op.op_id,
            received_at=received_at,
            created_at=utcnow(),
        )
        session.add(change_entry)
        session.flush()
        session.add(
            ProcessedOp(
                op_id=op.op_id,
                user_id=user_id,
                client_id=client_id,
                entity_type=op.entity_type,
                entity_sync_id=existing.sync_id,
                operation="delete",
                status="applied",
                change_seq=change_entry.seq,
                received_at=received_at,
                processed_at=utcnow(),
            )
        )
        return SyncOpResult(
            op_id=op.op_id,
            entity_type=op.entity_type,
            entity_sync_id=existing.sync_id,
            status="applied",
            change_seq=change_entry.seq,
            received_at=received_at,
        )

    # 3. Handle upsert
    if existing is not None:
        if existing.deleted_at is not None:
            existing_deleted = ensure_utc(existing.deleted_at)
            # Tightening #1: strictly newer than deleted_at required to resurrect a tombstone
            if incoming_updated_at <= existing_deleted:
                session.add(
                    ProcessedOp(
                        op_id=op.op_id,
                        user_id=user_id,
                        client_id=client_id,
                        entity_type=op.entity_type,
                        entity_sync_id=op.entity_sync_id,
                        operation="upsert",
                        status="ignored_stale",
                        change_seq=None,
                        received_at=received_at,
                        processed_at=utcnow(),
                    )
                )
                return SyncOpResult(
                    op_id=op.op_id,
                    entity_type=op.entity_type,
                    entity_sync_id=op.entity_sync_id,
                    status="ignored_stale",
                    received_at=received_at,
                )

            old_sync_id = existing.sync_id
            existing.deleted_at = None
            if matched_by_natural_key and existing.sync_id != op.entity_sync_id:
                existing.sync_id = op.entity_sync_id
            revived_tombstone = True
            logger.info(
                "Revived soft-deleted %s tombstone (old_sync_id=%s, new_sync_id=%s, "
                "matched_by_natural_key=%s, deleted_at=%s, incoming_updated_at=%s)",
                op.entity_type,
                old_sync_id,
                existing.sync_id,
                matched_by_natural_key,
                existing_deleted.isoformat(),
                incoming_updated_at.isoformat(),
            )
        else:
            existing_updated = ensure_utc(existing.updated_at)
            if incoming_updated_at < existing_updated:
                session.add(
                    ProcessedOp(
                        op_id=op.op_id,
                        user_id=user_id,
                        client_id=client_id,
                        entity_type=op.entity_type,
                        entity_sync_id=op.entity_sync_id,
                        operation="upsert",
                        status="ignored_stale",
                        change_seq=None,
                        received_at=received_at,
                        processed_at=utcnow(),
                    )
                )
                return SyncOpResult(
                    op_id=op.op_id,
                    entity_type=op.entity_type,
                    entity_sync_id=op.entity_sync_id,
                    status="ignored_stale",
                    received_at=received_at,
                )

        for field_name, val in resolved_fields.items():
            setattr(existing, field_name, val)
        existing.updated_at = incoming_updated_at
        existing.sync_state = "synced"
        session.add(existing)
        target_obj = existing
    else:
        target_obj = model(
            sync_id=op.entity_sync_id,
            updated_at=incoming_updated_at,
            deleted_at=None,
            sync_state="synced",
            **resolved_fields,
        )
        session.add(target_obj)

    session.flush()

    if isinstance(target_obj, _GRADE_AFFECTING_MODELS) and getattr(target_obj, "subject_id", None) is not None:
        if dirty_subject_ids is not None:
            dirty_subject_ids.add(target_obj.subject_id)

    change_entry = ChangeLog(
        user_id=user_id,
        entity_type=op.entity_type,
        entity_sync_id=target_obj.sync_id,
        operation="upsert",
        payload_json=serialize_entity_json(session, target_obj),
        updated_at=incoming_updated_at,
        deleted_at=None,
        origin_client_id=client_id,
        origin_op_id=op.op_id,
        received_at=received_at,
        created_at=utcnow(),
    )
    session.add(change_entry)
    session.flush()

    session.add(
        ProcessedOp(
            op_id=op.op_id,
            user_id=user_id,
            client_id=client_id,
            entity_type=op.entity_type,
            entity_sync_id=target_obj.sync_id,
            operation="upsert",
            status="applied",
            change_seq=change_entry.seq,
            received_at=received_at,
            processed_at=utcnow(),
        )
    )

    return SyncOpResult(
        op_id=op.op_id,
        entity_type=op.entity_type,
        entity_sync_id=target_obj.sync_id,
        status="applied",
        change_seq=change_entry.seq,
        received_at=received_at,
        revived_tombstone=revived_tombstone,
    )


def apply_sync_push_batch(
    session: Session,
    *,
    user_id: uuid.UUID,
    request: SyncPushRequest,
) -> SyncPushResponse:
    """Apply a batch of sync push operations and defer subject recalculation until after commit."""
    results: list[SyncOpResult] = []
    dirty_subject_ids: set[int] = set()
    deleted_subject_ids: set[int] = set()

    with suppress_sync_hooks(session):
        for op in request.ops:
            res = apply_sync_operation(
                session,
                user_id=user_id,
                client_id=request.client_id,
                op=op,
                dirty_subject_ids=dirty_subject_ids,
                deleted_subject_ids=deleted_subject_ids,
            )
            results.append(res)
        session.commit()

    # Tightening #3: deferred GradeCalculator.sync_subject_total() after commit,
    # skipping any subject_ids deleted in the batch.
    session.info["_sync_dirty_subject_ids"] = dirty_subject_ids
    session.info["_sync_deleted_subject_ids"] = deleted_subject_ids
    flush_deferred_recalculations(session)

    return SyncPushResponse(results=results, server_time=utcnow())


def pull_changes(
    session: Session,
    *,
    user_id: uuid.UUID,
    since_seq: int = 0,
    limit: int = 100,
    exclude_client_id: Optional[str] = None,
    unacked_op_ids: Optional[set[str]] = None,
    acked_op_ids: Optional[set[str]] = None,
) -> SyncPullResponse:
    """Fetch ordered delta entries from change_log after ``since_seq``.

    Tightening #2 (partial-ack safety for ``exclude_client_id``):
    - If ``acked_op_ids`` is provided: a row from ``exclude_client_id`` is ONLY
      excluded when ``row.origin_op_id`` is explicitly in ``acked_op_ids``.
    - Else if ``unacked_op_ids`` is non-empty: a row from ``exclude_client_id`` is
      ONLY excluded when ``row.origin_op_id`` is present and NOT in ``unacked_op_ids``.
      Any op that was only partially acked (still in ``unacked_op_ids``) is NOT hidden.
    - Else: rows with ``origin_client_id == exclude_client_id`` are excluded.
    """
    stmt = (
        select(ChangeLog)
        .where(
            ChangeLog.seq > since_seq,
            or_(ChangeLog.user_id == user_id, ChangeLog.user_id.is_(None)),
        )
        .order_by(ChangeLog.seq.asc())
        .limit(limit + 1)
    )
    rows = list(session.execute(stmt).scalars().all())
    has_more = len(rows) > limit
    page_rows = rows[:limit]

    next_cursor = since_seq
    changes: list[ChangeLogEntryOut] = []

    for row in page_rows:
        if row.seq is not None and row.seq > next_cursor:
            next_cursor = row.seq

        if exclude_client_id and row.origin_client_id == exclude_client_id:
            if acked_op_ids is not None:
                if row.origin_op_id is not None and row.origin_op_id in acked_op_ids:
                    continue
            elif unacked_op_ids:
                if row.origin_op_id is not None and row.origin_op_id not in unacked_op_ids:
                    continue
            else:
                continue

        changes.append(
            ChangeLogEntryOut(
                seq=int(row.seq or 0),
                entity_type=row.entity_type,
                entity_sync_id=row.entity_sync_id,
                operation=row.operation,  # type: ignore[arg-type]
                payload=json.loads(row.payload_json or "{}"),
                updated_at=ensure_utc(row.updated_at),
                deleted_at=ensure_utc(row.deleted_at) if row.deleted_at is not None else None,
                origin_client_id=row.origin_client_id,
                origin_op_id=row.origin_op_id,
                received_at=ensure_utc(row.received_at),
            )
        )

    return SyncPullResponse(
        changes=changes,
        next_cursor=next_cursor,
        has_more=has_more,
        server_time=utcnow(),
    )


def build_client_pull_args(session: Session, client_id: str) -> dict[str, Any]:
    """Build pull filter kwargs for a client, preserving any unacked/partially-acked ops."""
    unacked_rows = session.execute(
        select(Outbox.op_id).where(Outbox.status.in_(["pending", "failed"]))
    ).scalars().all()
    unacked_ids = set(unacked_rows)
    return {
        "exclude_client_id": client_id,
        "unacked_op_ids": unacked_ids,
    }


__all__ = [
    "suppress_sync_hooks",
    "get_sync_meta",
    "set_sync_meta",
    "is_pure_local_mode",
    "set_pure_local_mode",
    "soft_delete_entity",
    "flush_deferred_recalculations",
    "register_sync_hooks",
    "unregister_sync_hooks",
    "apply_sync_operation",
    "apply_sync_push_batch",
    "pull_changes",
    "build_client_pull_args",
]
