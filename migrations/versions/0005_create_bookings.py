"""Create client bookings and prevent overlapping active slots.

Revision ID: 0005
Revises: 0004
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ExcludeConstraint

revision: str = "0005"
down_revision: str = "0004"
branch_labels = None
depends_on = None

SLOT_CONSTRAINT = "bookings_slot_overlap"


def upgrade() -> None:
    dialect = op.get_context().dialect.name
    constraints = []
    if dialect == "postgresql":
        constraints.append(
            ExcludeConstraint(
                (sa.func.tstzrange(sa.column("starts_at"), sa.column("ends_at"), "[)"), "&&"),
                where="status IN ('pending', 'confirmed')",
                name=SLOT_CONSTRAINT,
            )
        )

    op.create_table(
        "bookings",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("client_id", sa.Uuid(), nullable=False),
        sa.Column("vehicle_id", sa.Uuid(), nullable=False),
        sa.Column("service_id", sa.Uuid(), nullable=False),
        sa.Column("service_name", sa.Text(), nullable=False),
        sa.Column("service_price", sa.Numeric(12, 2), nullable=False),
        sa.Column("service_duration_minutes", sa.Integer(), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(9), server_default="pending", nullable=False),
        sa.Column("mechanic_id", sa.Uuid(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'confirmed', 'cancelled')",
            name=op.f("ck_bookings_booking_status"),
        ),
        sa.CheckConstraint("ends_at > starts_at", name=op.f("ck_bookings_positive_interval")),
        sa.ForeignKeyConstraint(
            ["client_id"], ["users.id"], name=op.f("fk_bookings_client_id_users")
        ),
        sa.ForeignKeyConstraint(
            ["mechanic_id"], ["users.id"], name=op.f("fk_bookings_mechanic_id_users")
        ),
        sa.ForeignKeyConstraint(
            ["vehicle_id"], ["vehicles.id"], name=op.f("fk_bookings_vehicle_id_vehicles")
        ),
        sa.ForeignKeyConstraint(
            ["service_id"], ["services.id"], name=op.f("fk_bookings_service_id_services")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_bookings")),
        *constraints,
    )
    op.create_index(op.f("ix_bookings_client_id"), "bookings", ["client_id"])

    if dialect == "sqlite":
        # SQLite serializes writers, so the overlap check and each write are atomic.
        for event, other_booking in (("INSERT", ""), ("UPDATE", "AND existing.id != OLD.id")):
            op.execute(
                f"""
                CREATE TRIGGER bookings_slot_{event.lower()} BEFORE {event} ON bookings
                WHEN NEW.status IN ('pending', 'confirmed') AND EXISTS (
                    SELECT 1 FROM bookings AS existing
                    WHERE existing.status IN ('pending', 'confirmed')
                      AND existing.starts_at < NEW.ends_at AND existing.ends_at > NEW.starts_at
                      {other_booking}
                )
                BEGIN
                    SELECT RAISE(ABORT, '{SLOT_CONSTRAINT}');
                END
                """
            )


def downgrade() -> None:
    op.drop_index(op.f("ix_bookings_client_id"), table_name="bookings")
    op.drop_table("bookings")
