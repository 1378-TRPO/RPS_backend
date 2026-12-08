"""Add manager comments and create work orders for confirmed assignments.

Revision ID: 0006
Revises: 0005
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("bookings", sa.Column("manager_comment", sa.Text(), nullable=True))
    op.create_index("ix_bookings_mechanic_id_starts_at", "bookings", ["mechanic_id", "starts_at"])
    op.create_table(
        "work_orders",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("booking_id", sa.Uuid(), nullable=False),
        sa.Column("status", sa.String(11), server_default="scheduled", nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "status IN ('scheduled', 'in_progress', 'done')",
            name=op.f("ck_work_orders_work_order_status"),
        ),
        sa.ForeignKeyConstraint(
            ["booking_id"], ["bookings.id"], name=op.f("fk_work_orders_booking_id_bookings")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_work_orders")),
        sa.UniqueConstraint("booking_id", name=op.f("uq_work_orders_booking_id")),
    )
    if op.get_context().dialect.name == "postgresql":
        order_id = sa.func.gen_random_uuid()
    else:
        order_id = sa.func.lower(sa.func.hex(sa.func.randomblob(16)))

    bookings = sa.table("bookings", sa.column("id"), sa.column("status"), sa.column("mechanic_id"))
    orders = sa.table("work_orders", sa.column("id"), sa.column("booking_id"))
    op.execute(
        orders.insert().from_select(
            ["id", "booking_id"],
            sa.select(order_id, bookings.c.id).where(
                bookings.c.status == "confirmed", bookings.c.mechanic_id.is_not(None)
            ),
        )
    )


def downgrade() -> None:
    op.drop_table("work_orders")
    op.drop_index("ix_bookings_mechanic_id_starts_at", table_name="bookings")
    op.drop_column("bookings", "manager_comment")
