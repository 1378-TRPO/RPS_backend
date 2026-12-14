import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from typing import Protocol
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import ValidationError
from pydantic_settings import SettingsError
from sqlalchemy import Select, Update, select, update
from sqlalchemy.orm import Session, contains_eager, joinedload

from app.core.config import SMTPSettings
from app.models import (
    Booking,
    BookingConfirmationNotification,
    BookingStatus,
    User,
    Vehicle,
    WorkOrder,
    WorkOrderCompletionNotification,
    WorkOrderStatus,
)
from app.services.smtp_sender import SMTPNotificationSender

logger = logging.getLogger(__name__)
BOOKING_EMAIL_FIELDS = (
    joinedload(Booking.client).load_only(User.email),
    joinedload(Booking.vehicle).load_only(Vehicle.make, Vehicle.model, Vehicle.year),
)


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


@lru_cache
def get_notification_sender() -> NotificationSender:
    try:
        settings = SMTPSettings()
    except (ValidationError, SettingsError):
        logger.warning("SMTP configuration is invalid; email sending is disabled")
        return NoopNotificationSender()
    if settings.host is None or settings.port is None or settings.from_address is None:
        return NoopNotificationSender()
    return SMTPNotificationSender(
        host=settings.host,
        port=settings.port,
        from_address=settings.from_address,
        tls_mode=settings.tls_mode,
        username=settings.username,
        password=settings.password,
    )


def booking_email_details(booking: Booking) -> str:
    vehicle = booking.vehicle
    return (
        f"Услуга: {booking.service_name}\n"
        f"Стоимость на момент записи: {booking.service_price:.2f}\n"
        f"Длительность услуги: {booking.service_duration_minutes} мин.\n"
        f"Автомобиль: {vehicle.make} {vehicle.model}, {vehicle.year} г.\n"
    )


def render_booking_confirmation(booking: Booking, zone: ZoneInfo) -> EmailMessage:
    start = booking.starts_at.astimezone(zone)
    end = booking.ends_at.astimezone(zone)
    return EmailMessage(
        recipient=booking.client.email,
        subject="Запись на обслуживание подтверждена",
        body=(
            "Ваша запись на обслуживание подтверждена.\n\n"
            f"{booking_email_details(booking)}"
            f"Время визита ({zone.key}): {start:%d.%m.%Y %H:%M %z} — "
            f"{end:%d.%m.%Y %H:%M %z}\n"
            "Статус: подтверждена."
        ),
    )


def render_work_order_completion(order: WorkOrder, zone: ZoneInfo) -> EmailMessage:
    if order.completed_at is None:
        raise ValueError("A completed work order requires a completion time")
    ready_at = order.completed_at.astimezone(zone)
    booking = order.booking
    return EmailMessage(
        recipient=booking.client.email,
        subject="Автомобиль готов к выдаче",
        body=(
            "Работа по вашему автомобилю завершена.\n\n"
            f"{booking_email_details(booking)}"
            f"Дата готовности ({zone.key}): {ready_at:%d.%m.%Y %H:%M %z}\n"
            "Статус: готово."
        ),
    )


class BookingNotifications:
    def __init__(self, db: Session, sender: NotificationSender, timezone: str) -> None:
        self.db = db
        self.sender = sender
        self.timezone = timezone

    def booking_confirmed(self, booking_id: UUID) -> None:
        claim = (
            update(BookingConfirmationNotification)
            .where(
                BookingConfirmationNotification.booking_id == booking_id,
                BookingConfirmationNotification.processed_at.is_(None),
            )
            .returning(BookingConfirmationNotification.booking_id)
        )
        booking = (
            select(Booking)
            .options(*BOOKING_EMAIL_FIELDS)
            .where(Booking.id == booking_id, Booking.status == BookingStatus.CONFIRMED)
        )
        self._send_once(
            claim,
            booking,
            render_booking_confirmation,
            "Booking confirmation",
            booking_id,
        )

    def work_order_completed(self, work_order_id: UUID) -> None:
        claim = (
            update(WorkOrderCompletionNotification)
            .where(
                WorkOrderCompletionNotification.work_order_id == work_order_id,
                WorkOrderCompletionNotification.processed_at.is_(None),
            )
            .returning(WorkOrderCompletionNotification.work_order_id)
        )
        order = (
            select(WorkOrder)
            .join(WorkOrder.booking)
            .options(contains_eager(WorkOrder.booking).options(*BOOKING_EMAIL_FIELDS))
            .where(
                WorkOrder.id == work_order_id,
                WorkOrder.status == WorkOrderStatus.DONE,
                WorkOrder.invoice.has(),
                Booking.status == BookingStatus.CONFIRMED,
            )
        )
        self._send_once(
            claim,
            order,
            render_work_order_completion,
            "Work order completion",
            work_order_id,
        )

    def _send_once[T](
        self,
        claim: Update,
        details: Select[tuple[T]],
        render: Callable[[T, ZoneInfo], EmailMessage],
        event_name: str,
        event_id: UUID,
    ) -> None:
        """Process an event after the originating transaction has committed."""
        try:
            with self.db.begin():
                if self.db.scalar(claim.values(processed_at=datetime.now(UTC))) is None:
                    return
                record = self.db.scalar(details)
                if record is None:
                    return
                message = render(record, ZoneInfo(self.timezone))

            # Commit the processing claim before calling a transport that may fail after sending.
            logger.info("%s notification processing started for %s", event_name, event_id)
            self.sender.send(message)
        except Exception:
            logger.warning("%s notification failed for %s", event_name, event_id)
