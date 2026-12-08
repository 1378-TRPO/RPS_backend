from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, DateTime, Enum, ForeignKey, Index, Numeric, Text, Uuid, func
from sqlalchemy.dialects.postgresql import ExcludeConstraint
from sqlalchemy.engine import Dialect
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.types import TypeDecorator

from app.db.base import Base
from app.models.user import User
from app.models.vehicle import Vehicle

if TYPE_CHECKING:
    from app.models.work_order import WorkOrder

BOOKING_SLOT_CONSTRAINT = "bookings_slot_overlap"


class BookingStatus(StrEnum):
    PENDING = "pending"
    CONFIRMED = "confirmed"
    CANCELLED = "cancelled"


class UTCDateTime(TypeDecorator[datetime]):
    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if value.utcoffset() is None:
            raise ValueError("Booking timestamps must include an offset")
        return value.astimezone(UTC)

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        # SQLite discards the timezone offset. Stored values are already UTC.
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


class Booking(Base):
    __tablename__ = "bookings"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    client_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"), index=True)
    vehicle_id: Mapped[UUID] = mapped_column(ForeignKey("vehicles.id"))
    service_id: Mapped[UUID] = mapped_column(ForeignKey("services.id"))
    service_name: Mapped[str] = mapped_column(Text)
    service_price: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    service_duration_minutes: Mapped[int]
    starts_at: Mapped[datetime] = mapped_column(UTCDateTime())
    ends_at: Mapped[datetime] = mapped_column(UTCDateTime())
    status: Mapped[BookingStatus] = mapped_column(
        Enum(
            BookingStatus,
            name="booking_status",
            native_enum=False,
            create_constraint=True,
            validate_strings=True,
            values_callable=lambda statuses: [status.value for status in statuses],
        ),
        default=BookingStatus.PENDING,
        server_default=BookingStatus.PENDING.value,
    )
    mechanic_id: Mapped[UUID | None] = mapped_column(ForeignKey("users.id"))
    manager_comment: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), server_default=func.now(), onupdate=func.now()
    )

    vehicle: Mapped[Vehicle] = relationship()
    client: Mapped[User] = relationship(foreign_keys=[client_id])
    mechanic: Mapped[User | None] = relationship(foreign_keys=[mechanic_id])
    work_order: Mapped["WorkOrder | None"] = relationship(back_populates="booking")

    __table_args__ = (
        Index("ix_bookings_mechanic_id_starts_at", "mechanic_id", "starts_at"),
        CheckConstraint("ends_at > starts_at", name="positive_interval"),
        ExcludeConstraint(
            (func.tstzrange(starts_at, ends_at, "[)"), "&&"),
            where="status IN ('pending', 'confirmed')",
            name=BOOKING_SLOT_CONSTRAINT,
        ).ddl_if(dialect="postgresql"),
    )
