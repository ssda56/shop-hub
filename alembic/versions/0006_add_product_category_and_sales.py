"""Add product category and sales count with backfills and composite indexes.

Revision ID: 0006_add_product_category_sales
Revises: 0005_add_payment_records
Create Date: 2026-12-20 10:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0006_add_product_category_sales"
down_revision: str | None = "0005_add_payment_records"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _backfill_product_metadata() -> None:
    """Idempotently derive categories and sold units from existing demo data."""
    products = sa.table(
        "t_product",
        sa.column("id", sa.BigInteger),
        sa.column("title", sa.String),
        sa.column("category", sa.String),
        sa.column("sales_count", sa.Integer),
    )
    category_case = sa.case(
        (
            sa.or_(
                products.c.title.like("%键鼠%"),
                products.c.title.like("%鼠标%"),
                products.c.title.like("%键盘%"),
            ),
            "PERIPHERALS",
        ),
        (products.c.title.like("%显示%"), "DISPLAY"),
        (
            sa.or_(products.c.title.like("%耳机%"), products.c.title.like("%音箱%")),
            "AUDIO",
        ),
        (products.c.title.like("%充电%"), "CHARGING"),
        else_="ACCESSORIES",
    )
    op.execute(products.update().values(category=category_case))

    order_items = sa.table(
        "t_order_item",
        sa.column("order_id", sa.BigInteger),
        sa.column("product_id", sa.BigInteger),
        sa.column("quantity", sa.Integer),
    )
    orders = sa.table(
        "t_order",
        sa.column("id", sa.BigInteger),
        sa.column("status", sa.String),
    )
    sold_units = (
        sa.select(sa.func.coalesce(sa.func.sum(order_items.c.quantity), 0))
        .select_from(order_items.join(orders, orders.c.id == order_items.c.order_id))
        .where(
            order_items.c.product_id == products.c.id,
            orders.c.status.in_(("PAID", "SHIPPED", "COMPLETED")),
        )
        .correlate(products)
        .scalar_subquery()
    )
    op.execute(products.update().values(sales_count=sold_units))


def upgrade() -> None:
    op.add_column(
        "t_product",
        sa.Column(
            "category",
            sa.String(length=32),
            nullable=False,
            server_default=sa.text("'ACCESSORIES'"),
        ),
    )
    op.add_column(
        "t_product",
        sa.Column("sales_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
    )
    op.create_index(
        "idx_product_status_category_price",
        "t_product",
        ["status", "category", "price"],
        unique=False,
    )
    op.create_index(
        "idx_product_status_sales",
        "t_product",
        ["status", "sales_count"],
        unique=False,
    )
    _backfill_product_metadata()


def downgrade() -> None:
    op.drop_index("idx_product_status_sales", table_name="t_product")
    op.drop_index("idx_product_status_category_price", table_name="t_product")
    op.drop_column("t_product", "sales_count")
    op.drop_column("t_product", "category")
