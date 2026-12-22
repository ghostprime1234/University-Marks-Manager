"""Add sync metadata columns and outbox/sync_meta/processed_ops/change_log tables."""

from __future__ import annotations

from datetime import datetime, timezone
import uuid

from alembic import context, op
import sqlalchemy as sa


revision = "024_add_sync_metadata"
down_revision = "023_supabase_auth"
branch_labels = None
depends_on = None

SYNCED_TABLES = (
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


def _bigint_type() -> sa.types.TypeEngine:
    return sa.BigInteger().with_variant(sa.Integer(), "sqlite")


def _create_sync_tables(existing_tables: set[str] | None = None) -> None:
    def _should_create(name: str) -> bool:
        return existing_tables is None or name not in existing_tables

    if _should_create("outbox"):
        op.create_table(
            "outbox",
            sa.Column("id", _bigint_type(), primary_key=True, autoincrement=True),
            sa.Column("op_id", sa.String(), nullable=False),
            sa.Column("entity_type", sa.String(), nullable=False),
            sa.Column("entity_sync_id", sa.String(), nullable=False),
            sa.Column("operation", sa.String(), nullable=False),
            sa.Column("payload_json", sa.Text(), nullable=False, server_default="{}"),
            sa.Column("client_updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("status", sa.String(), nullable=False, server_default="pending"),
            sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_outbox_op_id", "outbox", ["op_id"], unique=True)
        op.create_index("ix_outbox_entity_type", "outbox", ["entity_type"])
        op.create_index("ix_outbox_entity_sync_id", "outbox", ["entity_sync_id"])
        op.create_index("ix_outbox_status", "outbox", ["status"])

    if _should_create("sync_meta"):
        op.create_table(
            "sync_meta",
            sa.Column("key", sa.String(), primary_key=True),
            sa.Column("value", sa.Text(), nullable=False, server_default=""),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )

    if _should_create("processed_ops"):
        op.create_table(
            "processed_ops",
            sa.Column("op_id", sa.String(), primary_key=True),
            sa.Column("user_id", sa.Uuid(), nullable=False),
            sa.Column("client_id", sa.String(), nullable=True),
            sa.Column("entity_type", sa.String(), nullable=False),
            sa.Column("entity_sync_id", sa.String(), nullable=False),
            sa.Column("operation", sa.String(), nullable=False),
            sa.Column("status", sa.String(), nullable=False),
            sa.Column("change_seq", _bigint_type(), nullable=True),
            sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("processed_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_processed_ops_user_id", "processed_ops", ["user_id"])
        op.create_index("ix_processed_ops_client_id", "processed_ops", ["client_id"])
        op.create_index("ix_processed_ops_entity_sync_id", "processed_ops", ["entity_sync_id"])

    if _should_create("change_log"):
        op.create_table(
            "change_log",
            sa.Column("seq", _bigint_type(), primary_key=True, autoincrement=True),
            sa.Column("user_id", sa.Uuid(), nullable=True),
            sa.Column("entity_type", sa.String(), nullable=False),
            sa.Column("entity_sync_id", sa.String(), nullable=False),
            sa.Column("operation", sa.String(), nullable=False),
            sa.Column("payload_json", sa.Text(), nullable=False, server_default="{}"),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("origin_client_id", sa.String(), nullable=True),
            sa.Column("origin_op_id", sa.String(), nullable=True),
            sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_change_log_user_id", "change_log", ["user_id"])
        op.create_index("ix_change_log_entity_type", "change_log", ["entity_type"])
        op.create_index("ix_change_log_entity_sync_id", "change_log", ["entity_sync_id"])
        op.create_index("ix_change_log_origin_client_id", "change_log", ["origin_client_id"])
        op.create_index("ix_change_log_origin_op_id", "change_log", ["origin_op_id"])
        op.create_index("ix_change_log_user_seq", "change_log", ["user_id", "seq"])


def upgrade() -> None:
    mig_ctx = context.get_context()
    dialect = mig_ctx.dialect.name
    offline = context.is_offline_mode()

    if dialect == "postgresql":
        for table in SYNCED_TABLES:
            op.execute(sa.text(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS sync_id VARCHAR"))
            op.execute(
                sa.text(
                    f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS updated_at "
                    "TIMESTAMP WITH TIME ZONE DEFAULT NOW()"
                )
            )
            op.execute(
                sa.text(
                    f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS deleted_at "
                    "TIMESTAMP WITH TIME ZONE"
                )
            )
            op.execute(
                sa.text(
                    f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS sync_state "
                    "VARCHAR DEFAULT 'synced'"
                )
            )
            op.execute(
                sa.text(
                    f"UPDATE {table} SET sync_id = gen_random_uuid()::text WHERE sync_id IS NULL"
                )
            )
            op.execute(
                sa.text(f"UPDATE {table} SET updated_at = NOW() WHERE updated_at IS NULL")
            )
            op.execute(
                sa.text(f"UPDATE {table} SET sync_state = 'synced' WHERE sync_state IS NULL")
            )
            op.execute(sa.text(f"ALTER TABLE {table} ALTER COLUMN sync_id SET NOT NULL"))
            op.execute(sa.text(f"ALTER TABLE {table} ALTER COLUMN updated_at SET NOT NULL"))
            op.execute(sa.text(f"ALTER TABLE {table} ALTER COLUMN sync_state SET NOT NULL"))
            op.execute(
                sa.text(
                    f"CREATE UNIQUE INDEX IF NOT EXISTS ix_{table}_sync_id ON {table} (sync_id)"
                )
            )
            op.execute(
                sa.text(
                    f"CREATE INDEX IF NOT EXISTS ix_{table}_updated_at ON {table} (updated_at)"
                )
            )
            op.execute(
                sa.text(
                    f"CREATE INDEX IF NOT EXISTS ix_{table}_deleted_at ON {table} (deleted_at)"
                )
            )
            op.execute(
                sa.text(
                    f"CREATE INDEX IF NOT EXISTS ix_{table}_sync_state ON {table} (sync_state)"
                )
            )

        existing_tables: set[str] | None = None
        if not offline:
            bind = op.get_bind()
            existing_tables = set(sa.inspect(bind).get_table_names())
        _create_sync_tables(existing_tables)
    else:
        # SQLite (and other non-Postgres dialects)
        if offline:
            for table in SYNCED_TABLES:
                op.add_column(table, sa.Column("sync_id", sa.String(), nullable=True))
                op.add_column(table, sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True))
                op.add_column(table, sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True))
                op.add_column(
                    table,
                    sa.Column("sync_state", sa.String(), nullable=True, server_default="synced"),
                )
                op.create_index(f"ix_{table}_sync_id", table, ["sync_id"], unique=True)
            _create_sync_tables(None)
            return

        bind = op.get_bind()
        inspector = sa.inspect(bind)
        existing_tables = set(inspector.get_table_names())
        now_iso = datetime.now(timezone.utc).isoformat()

        for table in SYNCED_TABLES:
            if table not in existing_tables:
                continue
            cols = {c["name"] for c in inspector.get_columns(table)}
            if "sync_id" not in cols:
                op.add_column(table, sa.Column("sync_id", sa.String(), nullable=True))
            if "updated_at" not in cols:
                op.add_column(table, sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True))
            if "deleted_at" not in cols:
                op.add_column(table, sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True))
            if "sync_state" not in cols:
                op.add_column(
                    table,
                    sa.Column("sync_state", sa.String(), nullable=True, server_default="synced"),
                )

            rows = bind.execute(sa.text(f"SELECT id FROM {table} WHERE sync_id IS NULL")).fetchall()
            for (row_id,) in rows:
                bind.execute(
                    sa.text(f"UPDATE {table} SET sync_id = :sid WHERE id = :rid"),
                    {"sid": str(uuid.uuid4()), "rid": row_id},
                )
            bind.execute(
                sa.text(f"UPDATE {table} SET updated_at = :now WHERE updated_at IS NULL"),
                {"now": now_iso},
            )
            bind.execute(
                sa.text(f"UPDATE {table} SET sync_state = 'synced' WHERE sync_state IS NULL")
            )
            bind.execute(
                sa.text(
                    f"CREATE UNIQUE INDEX IF NOT EXISTS ix_{table}_sync_id ON {table} (sync_id)"
                )
            )
            bind.execute(
                sa.text(
                    f"CREATE INDEX IF NOT EXISTS ix_{table}_updated_at ON {table} (updated_at)"
                )
            )
            bind.execute(
                sa.text(
                    f"CREATE INDEX IF NOT EXISTS ix_{table}_deleted_at ON {table} (deleted_at)"
                )
            )
            bind.execute(
                sa.text(
                    f"CREATE INDEX IF NOT EXISTS ix_{table}_sync_state ON {table} (sync_state)"
                )
            )

        _create_sync_tables(existing_tables)


def downgrade() -> None:
    mig_ctx = context.get_context()
    dialect = mig_ctx.dialect.name
    offline = context.is_offline_mode()

    for tbl in ("change_log", "processed_ops", "sync_meta", "outbox"):
        if offline or dialect == "postgresql":
            op.execute(sa.text(f"DROP TABLE IF EXISTS {tbl}"))
        else:
            bind = op.get_bind()
            if tbl in set(sa.inspect(bind).get_table_names()):
                op.drop_table(tbl)

    for table in SYNCED_TABLES:
        if dialect == "postgresql":
            op.execute(sa.text(f"DROP INDEX IF EXISTS ix_{table}_sync_id"))
            op.execute(sa.text(f"DROP INDEX IF EXISTS ix_{table}_updated_at"))
            op.execute(sa.text(f"DROP INDEX IF EXISTS ix_{table}_deleted_at"))
            op.execute(sa.text(f"DROP INDEX IF EXISTS ix_{table}_sync_state"))
            op.execute(sa.text(f"ALTER TABLE {table} DROP COLUMN IF EXISTS sync_state"))
            op.execute(sa.text(f"ALTER TABLE {table} DROP COLUMN IF EXISTS deleted_at"))
            op.execute(sa.text(f"ALTER TABLE {table} DROP COLUMN IF EXISTS updated_at"))
            op.execute(sa.text(f"ALTER TABLE {table} DROP COLUMN IF EXISTS sync_id"))
        elif not offline:
            bind = op.get_bind()
            inspector = sa.inspect(bind)
            if table not in set(inspector.get_table_names()):
                continue
            existing_cols = {c["name"] for c in inspector.get_columns(table)}
            for idx in ("sync_id", "updated_at", "deleted_at", "sync_state"):
                bind.execute(sa.text(f"DROP INDEX IF EXISTS ix_{table}_{idx}"))
            with op.batch_alter_table(table) as batch_op:
                for col_name in ("sync_state", "deleted_at", "updated_at", "sync_id"):
                    if col_name in existing_cols:
                        batch_op.drop_column(col_name)
