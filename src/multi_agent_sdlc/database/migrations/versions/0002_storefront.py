"""Add Touchline storefront catalog and test orders."""

import sqlalchemy as sa
from alembic import op

revision = "0002_storefront"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    tables = set(sa.inspect(bind).get_table_names())
    if "shop_products" not in tables:
        op.create_table(
            "shop_products",
            sa.Column("sku", sa.String(40), primary_key=True),
            sa.Column("name", sa.String(160), nullable=False),
            sa.Column("description", sa.String(500), nullable=False),
            sa.Column("price_paise", sa.Integer(), nullable=False),
            sa.Column("stock", sa.Integer(), nullable=False),
            sa.Column("category", sa.String(40), nullable=False),
            sa.Column("color", sa.String(24), nullable=False),
            sa.CheckConstraint("price_paise >= 0"),
            sa.CheckConstraint("stock >= 0"),
        )
    if "shop_orders" not in tables:
        op.create_table(
            "shop_orders",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("customer_name", sa.String(100), nullable=False),
            sa.Column("customer_email", sa.String(254), nullable=False),
            sa.Column("subtotal_paise", sa.Integer(), nullable=False),
            sa.Column("shipping_paise", sa.Integer(), nullable=False),
            sa.Column("total_paise", sa.Integer(), nullable=False),
            sa.Column("status", sa.String(32), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.CheckConstraint("subtotal_paise >= 0"),
            sa.CheckConstraint("shipping_paise >= 0"),
            sa.CheckConstraint("total_paise >= 0"),
        )
    if "shop_order_items" not in tables:
        op.create_table(
            "shop_order_items",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("order_id", sa.String(36), sa.ForeignKey("shop_orders.id"), nullable=False),
            sa.Column("product_sku", sa.String(40), nullable=False),
            sa.Column("product_name", sa.String(160), nullable=False),
            sa.Column("size", sa.String(4), nullable=False),
            sa.Column("quantity", sa.Integer(), nullable=False),
            sa.Column("unit_price_paise", sa.Integer(), nullable=False),
        )
    indexes = {idx["name"] for idx in sa.inspect(bind).get_indexes("shop_order_items")}
    if "ix_shop_order_items_order_id" not in indexes:
        op.create_index("ix_shop_order_items_order_id", "shop_order_items", ["order_id"])


def downgrade():
    op.drop_index("ix_shop_order_items_order_id", table_name="shop_order_items")
    op.drop_table("shop_order_items")
    op.drop_table("shop_orders")
    op.drop_table("shop_products")
