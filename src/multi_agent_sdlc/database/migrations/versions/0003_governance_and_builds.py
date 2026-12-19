"""Add governance tables, telemetry/budget columns, FKs, and audit immutability trigger."""

import sqlalchemy as sa
from alembic import op

revision = "0003_governance_and_builds"
down_revision = "0002_storefront"
branch_labels = None
depends_on = None


def _has_column(insp: sa.Inspector, table_name: str, col_name: str) -> bool:
    return col_name in {col["name"] for col in insp.get_columns(table_name)}


def _has_fk(insp: sa.Inspector, table_name: str, cols: list[str], referred_table: str) -> bool:
    for fk in insp.get_foreign_keys(table_name):
        if fk.get("constrained_columns") == cols and fk.get("referred_table") == referred_table:
            return True
    return False


def _fk_name(
    insp: sa.Inspector, table_name: str, cols: list[str], referred_table: str
) -> str | None:
    for fk in insp.get_foreign_keys(table_name):
        if fk.get("constrained_columns") == cols and fk.get("referred_table") == referred_table:
            name = fk.get("name")
            return str(name) if name is not None else None
    return None


def _has_index(insp: sa.Inspector, table_name: str, cols: list[str], name: str) -> bool:
    for idx in insp.get_indexes(table_name):
        if idx.get("name") == name or idx.get("column_names") == cols:
            return True
    return False


def upgrade():
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())

    if "project_builds" not in tables:
        op.create_table(
            "project_builds",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("project_id", sa.String(36), sa.ForeignKey("projects.id"), nullable=False),
            sa.Column("build_id", sa.String(64), nullable=False),
            sa.Column("directory", sa.String(500), nullable=False),
            sa.Column("status", sa.String(32), nullable=False, server_default="MATERIALIZED"),
            sa.Column("manifest_json", sa.JSON(), nullable=False),
            sa.Column("source_artifact_versions", sa.JSON(), nullable=False),
            sa.Column("sandbox_report_json", sa.JSON(), nullable=True),
            sa.Column(
                "created_by_actor_id",
                sa.String(36),
                sa.ForeignKey("actors.id"),
                nullable=True,
            ),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint(
                "project_id", "build_id", name="uq_project_builds_project_build_id"
            ),
        )
        insp = sa.inspect(bind)

    if "project_builds" in set(insp.get_table_names()) and not _has_index(
        insp, "project_builds", ["project_id"], "ix_project_builds_project_id"
    ):
        op.create_index("ix_project_builds_project_id", "project_builds", ["project_id"])

    if "system_flags" not in tables:
        op.create_table(
            "system_flags",
            sa.Column("key", sa.String(64), primary_key=True),
            sa.Column("value_json", sa.JSON(), nullable=False),
            sa.Column("updated_by_actor_id", sa.String(36), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )

    insp = sa.inspect(bind)

    if not _has_column(insp, "audit_events", "project_id"):
        op.add_column("audit_events", sa.Column("project_id", sa.String(36), nullable=True))
        insp = sa.inspect(bind)

    if not _has_index(insp, "audit_events", ["project_id"], "ix_audit_events_project_id"):
        op.create_index("ix_audit_events_project_id", "audit_events", ["project_id"])

    if not _has_column(insp, "tasks", "execution_budget"):
        op.add_column("tasks", sa.Column("execution_budget", sa.JSON(), nullable=True))

    if not _has_column(insp, "task_dependencies", "dependency_type"):
        op.add_column(
            "task_dependencies",
            sa.Column(
                "dependency_type",
                sa.String(32),
                nullable=False,
                server_default="FINISH_TO_START",
            ),
        )

    for col_name, col_type in (
        ("provider", sa.String(32)),
        ("model", sa.String(128)),
        ("input_tokens", sa.Integer()),
        ("output_tokens", sa.Integer()),
        ("latency_ms", sa.Integer()),
        ("cost_usd", sa.Float()),
    ):
        if not _has_column(insp, "agent_runs", col_name):
            op.add_column("agent_runs", sa.Column(col_name, col_type, nullable=True))

    insp = sa.inspect(bind)

    if not _has_fk(insp, "audit_events", ["project_id"], "projects"):
        with op.batch_alter_table("audit_events") as batch_op:
            batch_op.create_foreign_key(
                "fk_audit_events_project_id", "projects", ["project_id"], ["id"]
            )

    if not _has_fk(insp, "project_departments", ["manager_actor_id"], "actors"):
        with op.batch_alter_table("project_departments") as batch_op:
            batch_op.create_foreign_key(
                "fk_project_departments_manager_actor_id",
                "actors",
                ["manager_actor_id"],
                ["id"],
            )

    if not _has_fk(insp, "task_attempts", ["lease_owner"], "actors"):
        with op.batch_alter_table("task_attempts") as batch_op:
            batch_op.create_foreign_key(
                "fk_task_attempts_lease_owner", "actors", ["lease_owner"], ["id"]
            )

    if bind.dialect.name == "postgresql":
        op.execute(
            """
            CREATE OR REPLACE FUNCTION prevent_audit_events_mutation()
            RETURNS TRIGGER AS $$
            BEGIN
                RAISE EXCEPTION 'Audit events are immutable and cannot be %d', TG_OP;
            END;
            $$ LANGUAGE plpgsql;
            """
        )
        op.execute("DROP TRIGGER IF EXISTS trg_audit_events_immutable ON audit_events;")
        op.execute(
            """
            CREATE TRIGGER trg_audit_events_immutable
                BEFORE UPDATE OR DELETE ON audit_events
                FOR EACH ROW
                EXECUTE FUNCTION prevent_audit_events_mutation();
            """
        )


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("DROP TRIGGER IF EXISTS trg_audit_events_immutable ON audit_events;")
        op.execute("DROP FUNCTION IF EXISTS prevent_audit_events_mutation();")

    insp = sa.inspect(bind)

    fk_lease = _fk_name(insp, "task_attempts", ["lease_owner"], "actors")
    if fk_lease:
        with op.batch_alter_table("task_attempts") as batch_op:
            batch_op.drop_constraint(fk_lease, type_="foreignkey")

    fk_mgr = _fk_name(insp, "project_departments", ["manager_actor_id"], "actors")
    if fk_mgr:
        with op.batch_alter_table("project_departments") as batch_op:
            batch_op.drop_constraint(fk_mgr, type_="foreignkey")

    fk_audit = _fk_name(insp, "audit_events", ["project_id"], "projects")
    if fk_audit:
        with op.batch_alter_table("audit_events") as batch_op:
            batch_op.drop_constraint(fk_audit, type_="foreignkey")

    insp = sa.inspect(bind)
    for col_name in (
        "cost_usd",
        "latency_ms",
        "output_tokens",
        "input_tokens",
        "model",
        "provider",
    ):
        if _has_column(insp, "agent_runs", col_name):
            op.drop_column("agent_runs", col_name)

    if _has_column(insp, "task_dependencies", "dependency_type"):
        op.drop_column("task_dependencies", "dependency_type")

    if _has_column(insp, "tasks", "execution_budget"):
        op.drop_column("tasks", "execution_budget")

    if _has_index(insp, "audit_events", ["project_id"], "ix_audit_events_project_id"):
        op.drop_index("ix_audit_events_project_id", table_name="audit_events")

    if _has_column(insp, "audit_events", "project_id"):
        op.drop_column("audit_events", "project_id")

    tables = set(insp.get_table_names())
    if "system_flags" in tables:
        op.drop_table("system_flags")

    if "project_builds" in tables:
        if _has_index(insp, "project_builds", ["project_id"], "ix_project_builds_project_id"):
            op.drop_index("ix_project_builds_project_id", table_name="project_builds")
        op.drop_table("project_builds")
