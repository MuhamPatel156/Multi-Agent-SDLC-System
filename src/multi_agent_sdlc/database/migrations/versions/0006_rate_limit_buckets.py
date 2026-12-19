"""Add distributed rate_limit_buckets table."""

import sqlalchemy as sa
from alembic import op

revision = "0006_rate_limit_buckets"
down_revision = "0005_prod_auth_verify"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if "rate_limit_buckets" not in set(insp.get_table_names()):
        op.create_table(
            "rate_limit_buckets",
            sa.Column("bucket_key", sa.String(200), primary_key=True),
            sa.Column("window_started_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("hit_count", sa.Integer(), nullable=False, server_default="1"),
        )


def downgrade():
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if "rate_limit_buckets" in set(insp.get_table_names()):
        op.drop_table("rate_limit_buckets")
