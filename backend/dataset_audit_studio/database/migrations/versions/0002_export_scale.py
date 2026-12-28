"""Index task evidence and split new export snapshots from progress updates."""

import sqlalchemy as sa
from alembic import op

revision = "0002_export_scale"
down_revision = "0001_clean_slate_schema"
branch_labels = None
depends_on = None


def _begin_sqlite_ddl() -> None:
    # sqlite3's legacy transaction mode does not start a transaction for
    # CREATE/DROP. Tie all DDL to Alembic's revision update so an interrupted
    # index build can be retried without a partially upgraded schema.
    if op.get_context().as_sql:
        return
    conn = op.get_bind()
    if conn.dialect.name == "sqlite" and not conn.connection.driver_connection.in_transaction:
        conn.exec_driver_sql("BEGIN IMMEDIATE")


def upgrade() -> None:
    _begin_sqlite_ddl()
    # The new composite index covers lookups by the old prefix as well.
    op.create_index(
        "ix_evidence_task_code_sample", "evidence", ["task_id", "code", "sample_id", "id"]
    )
    op.create_index("ix_evidence_task_severity", "evidence", ["task_id", "severity"])
    op.drop_index("ix_evidence_task_code", table_name="evidence")
    # Old exports stay readable in place, including partially copied runs.
    op.create_table(
        "export_run_snapshots",
        sa.Column(
            "run_id",
            sa.String(36),
            sa.ForeignKey("export_runs.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("payload", sa.JSON(), nullable=False),
    )


def downgrade() -> None:
    _begin_sqlite_ddl()
    op.execute(
        "UPDATE export_runs SET input_snapshot_json = "
        "(SELECT payload FROM export_run_snapshots WHERE run_id = export_runs.id) "
        "WHERE id IN (SELECT run_id FROM export_run_snapshots)"
    )
    op.drop_table("export_run_snapshots")
    op.create_index("ix_evidence_task_code", "evidence", ["task_id", "code"])
    op.drop_index("ix_evidence_task_severity", table_name="evidence")
    op.drop_index("ix_evidence_task_code_sample", table_name="evidence")
