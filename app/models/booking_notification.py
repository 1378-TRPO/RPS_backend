from datetime import datetime
from uuid import UUID

from sqlalchemy import ForeignKey
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.booking import UTCDateTime


class BookingConfirmationNotification(Base):
    __tablename__ = "booking_confirmation_notifications"

    booking_id: Mapped[UUID] = mapped_column(ForeignKey("bookings.id"), primary_key=True)
    processed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
