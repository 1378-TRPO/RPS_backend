"""Record booking confirmation notifications and their processing attempts.

Revision ID: 0010
Revises: 0009
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0010"
down_revision: str = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "booking_confirmation_notifications",
        sa.Column("booking_id", sa.Uuid(), nullable=False),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["booking_id"],
            ["bookings.id"],
            name=op.f("fk_booking_confirmation_notifications_booking_id_bookings"),
        ),
        sa.PrimaryKeyConstraint("booking_id", name=op.f("pk_booking_confirmation_notifications")),
    )


def downgrade() -> None:
    op.drop_table("booking_confirmation_notifications")
