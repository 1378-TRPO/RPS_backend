import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import select, update
from sqlalchemy.orm import Session, joinedload

from app.models import Booking, BookingConfirmationNotification, BookingStatus, User, Vehicle

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class EmailMessage:
    recipient: str
    subject: str
    body: str


class NotificationSender(Protocol):
    def send(self, message: EmailMessage) -> None: ...


class NoopNotificationSender:
    def send(self, message: EmailMessage) -> None:
        pass


def get_notification_sender() -> NotificationSender:
    return NoopNotificationSender()


def render_booking_confirmation(booking: Booking, zone: ZoneInfo) -> EmailMessage:
    start = booking.starts_at.astimezone(zone)
    end = booking.ends_at.astimezone(zone)
    vehicle = booking.vehicle
    return EmailMessage(
        recipient=booking.client.email,
        subject="Запись на обслуживание подтверждена",
        body=(
            "Ваша запись на обслуживание подтверждена.\n\n"
            f"Услуга: {booking.service_name}\n"
            f"Стоимость на момент записи: {booking.service_price:.2f}\n"
            f"Длительность услуги: {booking.service_duration_minutes} мин.\n"
            f"Автомобиль: {vehicle.make} {vehicle.model}, {vehicle.year} г.\n"
            f"Время визита ({zone.key}): {start:%d.%m.%Y %H:%M %z} — "
            f"{end:%d.%m.%Y %H:%M %z}\n"
            "Статус: подтверждена."
        ),
    )


class BookingNotifications:
    def __init__(self, db: Session, sender: NotificationSender, timezone: str) -> None:
        self.db = db
        self.sender = sender
        self.timezone = timezone

    def booking_confirmed(self, booking_id: UUID) -> None:
        """Process a confirmation event after its booking transaction has committed."""
        try:
            with self.db.begin():
                statement = (
                    update(BookingConfirmationNotification)
                    .where(
                        BookingConfirmationNotification.booking_id == booking_id,
                        BookingConfirmationNotification.processed_at.is_(None),
                    )
                    .values(processed_at=datetime.now(UTC))
                    .returning(BookingConfirmationNotification.booking_id)
                )
                if self.db.scalar(statement) is None:
                    return

                booking = self.db.scalar(
                    select(Booking)
                    .options(
                        joinedload(Booking.client).load_only(User.email),
                        joinedload(Booking.vehicle).load_only(
                            Vehicle.make, Vehicle.model, Vehicle.year
                        ),
                    )
                    .where(Booking.id == booking_id, Booking.status == BookingStatus.CONFIRMED)
                )
                if booking is None:
                    return
                message = render_booking_confirmation(booking, ZoneInfo(self.timezone))

            # Commit the processing claim before calling a transport that may fail after sending.
            self.sender.send(message)
        except Exception:
            logger.warning("Booking confirmation notification failed for booking %s", booking_id)
