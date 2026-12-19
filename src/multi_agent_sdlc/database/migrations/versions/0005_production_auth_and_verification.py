"""Add customer email verification timestamp and verification/reset tokens."""

import sqlalchemy as sa
from alembic import op

revision = "0005_prod_auth_verify"
down_revision = "0004_customer_accounts"
branch_labels = None
depends_on = None


def _index_exists(insp: sa.Inspector, table: str, name: str) -> bool:
    return any(index["name"] == name for index in insp.get_indexes(table))


def upgrade():
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())

    if "customer_accounts" in tables:
        columns = {column["name"] for column in insp.get_columns("customer_accounts")}
        if "email_verified_at" not in columns:
            with op.batch_alter_table("customer_accounts") as batch_op:
                batch_op.add_column(
                    sa.Column("email_verified_at", sa.DateTime(timezone=True), nullable=True)
                )

    if "customer_tokens" not in set(sa.inspect(bind).get_table_names()):
        op.create_table(
            "customer_tokens",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column(
                "customer_account_id",
                sa.String(36),
                sa.ForeignKey("customer_accounts.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("token_type", sa.String(32), nullable=False),
            sa.Column("token_hash", sa.String(64), nullable=False),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
    insp = sa.inspect(bind)
    for name, column, unique in (
        ("ix_customer_tokens_customer_account_id", "customer_account_id", False),
        ("ix_customer_tokens_token_type", "token_type", False),
        ("ix_customer_tokens_token_hash", "token_hash", True),
        ("ix_customer_tokens_expires_at", "expires_at", False),
    ):
        if not _index_exists(insp, "customer_tokens", name):
            op.create_index(name, "customer_tokens", [column], unique=unique)


def downgrade():
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if "customer_tokens" in set(insp.get_table_names()):
        op.drop_table("customer_tokens")
    insp = sa.inspect(bind)
    if "customer_accounts" in set(insp.get_table_names()):
        columns = {column["name"] for column in insp.get_columns("customer_accounts")}
        if "email_verified_at" in columns:
            with op.batch_alter_table("customer_accounts") as batch_op:
                batch_op.drop_column("email_verified_at")
