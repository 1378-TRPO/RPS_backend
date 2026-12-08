"""Create one invoice per completed work order.

Revision ID: 0008
Revises: 0007
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0008"
down_revision: str = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    invoices = op.create_table(
        "invoices",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("work_order_id", sa.Uuid(), nullable=False),
        sa.Column("booking_id", sa.Uuid(), nullable=False),
        sa.Column("client_id", sa.Uuid(), nullable=False),
        sa.Column("service_name", sa.Text(), nullable=False),
        sa.Column("amount", sa.Numeric(12, 2), nullable=False),
        sa.Column("status", sa.String(6), server_default="unpaid", nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("paid_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("status IN ('unpaid', 'paid')", name=op.f("ck_invoices_invoice_status")),
        sa.ForeignKeyConstraint(
            ["work_order_id"],
            ["work_orders.id"],
            name=op.f("fk_invoices_work_order_id_work_orders"),
        ),
        sa.ForeignKeyConstraint(
            ["booking_id"], ["bookings.id"], name=op.f("fk_invoices_booking_id_bookings")
        ),
        sa.ForeignKeyConstraint(
            ["client_id"], ["users.id"], name=op.f("fk_invoices_client_id_users")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_invoices")),
        sa.UniqueConstraint("work_order_id", name=op.f("uq_invoices_work_order_id")),
    )

    if op.get_context().dialect.name == "postgresql":
        invoice_id = sa.func.gen_random_uuid()
    else:
        invoice_id = sa.func.lower(sa.func.hex(sa.func.randomblob(16)))

    orders = sa.table("work_orders", sa.column("id"), sa.column("booking_id"), sa.column("status"))
    bookings = sa.table(
        "bookings",
        sa.column("id"),
        sa.column("client_id"),
        sa.column("service_name"),
        sa.column("service_price"),
    )
    op.execute(
        invoices.insert().from_select(
            ["id", "work_order_id", "booking_id", "client_id", "service_name", "amount"],
            sa.select(
                invoice_id,
                orders.c.id,
                bookings.c.id,
                bookings.c.client_id,
                bookings.c.service_name,
                bookings.c.service_price,
            )
            .select_from(orders.join(bookings, bookings.c.id == orders.c.booking_id))
            .where(orders.c.status == "done"),
        )
    )


def downgrade() -> None:
    op.drop_table("invoices")
