"""Add AetherForge workspace, RAG, handover, subscription, and chat attachment tables."""

import sqlalchemy as sa
from alembic import op

revision = "0007_aetherforge_platform"
down_revision = "0006_rate_limit_buckets"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())

    # Optional profile fields on customer_accounts
    if "customer_accounts" in tables:
        cols = {c["name"] for c in insp.get_columns("customer_accounts")}
        if "full_name" not in cols:
            op.add_column(
                "customer_accounts", sa.Column("full_name", sa.String(160), nullable=True)
            )
        if "company_name" not in cols:
            op.add_column(
                "customer_accounts", sa.Column("company_name", sa.String(200), nullable=True)
            )
        if "role" not in cols:
            op.add_column("customer_accounts", sa.Column("role", sa.String(80), nullable=True))

    if "workspace_agent_configs" not in tables:
        op.create_table(
            "workspace_agent_configs",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column(
                "project_id",
                sa.String(36),
                sa.ForeignKey("projects.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("bot_code", sa.String(32), nullable=False),
            sa.Column("model_name", sa.String(128), nullable=False, server_default="default"),
            sa.Column("temperature", sa.Float(), nullable=False, server_default="0.2"),
            sa.Column("autonomy_level", sa.Integer(), nullable=False, server_default="85"),
            sa.Column("system_prompt", sa.Text(), nullable=False, server_default=""),
            sa.Column("permissions_json", sa.JSON(), nullable=False),
            sa.Column("hitl_gate_enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
            sa.UniqueConstraint("project_id", "bot_code", name="uq_workspace_agent_cfg_proj_bot"),
        )
        op.create_index(
            "ix_workspace_agent_configs_project_id", "workspace_agent_configs", ["project_id"]
        )

    if "workspace_rag_documents" not in tables:
        op.create_table(
            "workspace_rag_documents",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column(
                "project_id",
                sa.String(36),
                sa.ForeignKey("projects.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("filename", sa.String(255), nullable=False),
            sa.Column("content_type", sa.String(128), nullable=False, server_default="text/plain"),
            sa.Column("size_bytes", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("sha256", sa.String(64), nullable=False, server_default=""),
            sa.Column("status", sa.String(32), nullable=False, server_default="Indexed"),
            sa.Column("word_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("text_excerpt", sa.Text(), nullable=False, server_default=""),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index(
            "ix_workspace_rag_documents_project_id", "workspace_rag_documents", ["project_id"]
        )

    if "workspace_handover_configs" not in tables:
        op.create_table(
            "workspace_handover_configs",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column(
                "project_id",
                sa.String(36),
                sa.ForeignKey("projects.id", ondelete="CASCADE"),
                nullable=False,
                unique=True,
            ),
            sa.Column("portal_title", sa.String(200), nullable=False, server_default=""),
            sa.Column("portal_url", sa.String(300), nullable=False, server_default=""),
            sa.Column("custom_domain", sa.String(200), nullable=False, server_default=""),
            sa.Column("primary_color", sa.String(32), nullable=False, server_default="#22d3ee"),
            sa.Column("accent_color", sa.String(32), nullable=False, server_default="#8b5cf6"),
            sa.Column("typography", sa.String(80), nullable=False, server_default="Inter Tight"),
            sa.Column("logo_label", sa.String(120), nullable=False, server_default=""),
            sa.Column("allow_cms_edit", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column(
                "allow_view_artifacts", sa.Boolean(), nullable=False, server_default=sa.true()
            ),
            sa.Column("allow_feedback", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column(
                "allow_billing_transfer", sa.Boolean(), nullable=False, server_default=sa.false()
            ),
            sa.Column("checklist_json", sa.JSON(), nullable=False),
            sa.Column("invited_emails_json", sa.JSON(), nullable=False),
            sa.Column("handover_status", sa.String(32), nullable=False, server_default="DRAFT"),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index(
            "ix_workspace_handover_configs_project_id", "workspace_handover_configs", ["project_id"]
        )

    if "workspace_subscriptions" not in tables:
        op.create_table(
            "workspace_subscriptions",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column(
                "customer_account_id",
                sa.String(36),
                sa.ForeignKey("customer_accounts.id", ondelete="CASCADE"),
                nullable=False,
                unique=True,
            ),
            sa.Column("plan_code", sa.String(32), nullable=False, server_default="pro"),
            sa.Column("billing_cycle", sa.String(16), nullable=False, server_default="monthly"),
            sa.Column("status", sa.String(24), nullable=False, server_default="LOCAL_ACTIVE"),
            sa.Column("monthly_price_usd", sa.Integer(), nullable=False, server_default="149"),
            sa.Column("compute_hours_limit", sa.Integer(), nullable=False, server_default="150"),
            sa.Column("tokens_limit", sa.Integer(), nullable=False, server_default="10000000"),
            sa.Column("deliveries_limit", sa.Integer(), nullable=False, server_default="25"),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index(
            "ix_workspace_subscriptions_customer_account_id",
            "workspace_subscriptions",
            ["customer_account_id"],
        )

    if "project_chat_attachments" not in tables:
        op.create_table(
            "project_chat_attachments",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column(
                "project_id",
                sa.String(36),
                sa.ForeignKey("projects.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "customer_account_id",
                sa.String(36),
                sa.ForeignKey("customer_accounts.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "channel", sa.String(64), nullable=False, server_default="multi-agent-orchestrator"
            ),
            sa.Column("filename", sa.String(255), nullable=False),
            sa.Column("storage_key", sa.String(255), nullable=False),
            sa.Column(
                "content_type",
                sa.String(128),
                nullable=False,
                server_default="application/octet-stream",
            ),
            sa.Column("size_bytes", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index(
            "ix_project_chat_attachments_project_id", "project_chat_attachments", ["project_id"]
        )
        op.create_index(
            "ix_project_chat_attachments_customer_account_id",
            "project_chat_attachments",
            ["customer_account_id"],
        )


def downgrade():
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())
    for tbl in (
        "project_chat_attachments",
        "workspace_subscriptions",
        "workspace_handover_configs",
        "workspace_rag_documents",
        "workspace_agent_configs",
    ):
        if tbl in tables:
            op.drop_table(tbl)
    if "customer_accounts" in tables:
        cols = {c["name"] for c in insp.get_columns("customer_accounts")}
        for col in ("role", "company_name", "full_name"):
            if col in cols:
                op.drop_column("customer_accounts", col)
