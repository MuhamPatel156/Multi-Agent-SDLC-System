"""Add customer accounts, revocable sessions, and project ownership."""

import sqlalchemy as sa
from alembic import op

revision = "0004_customer_accounts"
down_revision = "0003_governance_and_builds"
branch_labels = None
depends_on = None


def _index_exists(insp: sa.Inspector, table: str, name: str) -> bool:
    return any(index["name"] == name for index in insp.get_indexes(table))


def upgrade():
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())
    if "customer_accounts" not in tables:
        op.create_table(
            "customer_accounts",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("email", sa.String(320), nullable=False),
            sa.Column("password_hash", sa.String(255), nullable=False),
            sa.Column("status", sa.String(16), nullable=False, server_default="ACTIVE"),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
    insp = sa.inspect(bind)
    if not _index_exists(insp, "customer_accounts", "ix_customer_accounts_email"):
        op.create_index("ix_customer_accounts_email", "customer_accounts", ["email"], unique=True)

    if "customer_sessions" not in set(sa.inspect(bind).get_table_names()):
        op.create_table(
            "customer_sessions",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column(
                "customer_account_id",
                sa.String(36),
                sa.ForeignKey("customer_accounts.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("token_hash", sa.String(64), nullable=False),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
    insp = sa.inspect(bind)
    for name, column, unique in (
        ("ix_customer_sessions_customer_account_id", "customer_account_id", False),
        ("ix_customer_sessions_token_hash", "token_hash", True),
        ("ix_customer_sessions_expires_at", "expires_at", False),
    ):
        if not _index_exists(insp, "customer_sessions", name):
            op.create_index(name, "customer_sessions", [column], unique=unique)

    insp = sa.inspect(bind)
    project_columns = {column["name"] for column in insp.get_columns("projects")}
    project_fks = insp.get_foreign_keys("projects")
    has_owner_fk = any(
        fk.get("constrained_columns") == ["customer_account_id"]
        and fk.get("referred_table") == "customer_accounts"
        for fk in project_fks
    )
    if "customer_account_id" not in project_columns or not has_owner_fk:
        with op.batch_alter_table("projects") as batch_op:
            if "customer_account_id" not in project_columns:
                batch_op.add_column(sa.Column("customer_account_id", sa.String(36), nullable=True))
            if not has_owner_fk:
                batch_op.create_foreign_key(
                    "fk_projects_customer_account_id",
                    "customer_accounts",
                    ["customer_account_id"],
                    ["id"],
                )
    insp = sa.inspect(bind)
    if not _index_exists(insp, "projects", "ix_projects_customer_account_id"):
        op.create_index("ix_projects_customer_account_id", "projects", ["customer_account_id"])


def downgrade():
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if "projects" in insp.get_table_names():
        columns = {column["name"] for column in insp.get_columns("projects")}
        if "customer_account_id" in columns:
            if _index_exists(insp, "projects", "ix_projects_customer_account_id"):
                op.drop_index("ix_projects_customer_account_id", table_name="projects")
            fks = insp.get_foreign_keys("projects")
            for fk in fks:
                fk_name = fk.get("name")
                if fk.get("constrained_columns") == ["customer_account_id"] and fk_name:
                    with op.batch_alter_table("projects") as batch_op:
                        batch_op.drop_constraint(fk_name, type_="foreignkey")
                        batch_op.drop_column("customer_account_id")
                    break
            else:
                with op.batch_alter_table("projects") as batch_op:
                    batch_op.drop_column("customer_account_id")
    for table in ("customer_sessions", "customer_accounts"):
        if table in set(sa.inspect(bind).get_table_names()):
            op.drop_table(table)
