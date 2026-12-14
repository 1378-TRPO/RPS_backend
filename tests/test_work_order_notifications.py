import logging
from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_booking_notifications import FakeSender
from test_booking_notifications import sender as sender
from test_manager_bookings import DAY_START, PATH, auth_headers, seed_actors, seed_booking

from app.core.config import AuthSettings, BookingScheduleSettings, get_booking_schedule
from app.models import BookingStatus, Invoice, WorkOrder, WorkOrderCompletionNotification
from app.models.work_order import WorkOrderStatus
from app.services.invoices import ensure_invoice
from app.services.notifications import BookingNotifications, EmailMessage

ORDERS_PATH = "/mechanic/work-orders"


def test_complete_sends_one_ready_email_using_the_booking_snapshot(
    client: TestClient, db: Session, sender: FakeSender, auth_settings: AuthSettings
) -> None:
    actors = seed_actors(db)
    booking = seed_booking(db, actors, DAY_START, mechanic=actors.mechanic)
    schedule = BookingScheduleSettings(_env_file=None, timezone="Asia/Yekaterinburg")
    client.app.dependency_overrides[get_booking_schedule] = lambda: schedule
    manager = auth_headers(actors.manager, auth_settings)
    mechanic = auth_headers(actors.mechanic, auth_settings)
    confirmation = client.patch(f"{PATH}/{booking.id}/confirm", headers=manager)
    assert confirmation.status_code == 200
    [confirmation_message] = sender.messages
    assert confirmation_message.subject == "Запись на обслуживание подтверждена"
    order_id = db.scalars(select(WorkOrder.id).where(WorkOrder.booking_id == booking.id)).one()
    url = f"{ORDERS_PATH}/{order_id}"
    assert client.patch(f"{url}/start", headers=mechanic).status_code == 200
    assert sender.messages == [confirmation_message]

    actors.service.name = "Услуга после изменения каталога"
    actors.service.price = Decimal("1.00")
    actors.service.duration_minutes = 15
    db.commit()
    response = client.patch(f"{url}/complete", headers=mechanic)
    assert response.status_code == 200
    assert response.json()["status"] == "done"
    zone = ZoneInfo(schedule.timezone)
    ready_at = datetime.fromisoformat(response.json()["completed_at"]).astimezone(zone)
    ready_message = EmailMessage(
        recipient=actors.owner.email,
        subject="Автомобиль готов к выдаче",
        body=(
            "Работа по вашему автомобилю завершена.\n\n"
            "Услуга: Diagnostics\n"
            "Стоимость на момент записи: 1250.50\n"
            "Длительность услуги: 45 мин.\n"
            "Автомобиль: Toyota Corolla, 2020 г.\n"
            f"Дата готовности (Asia/Yekaterinburg): {ready_at:%d.%m.%Y %H:%M %z}\n"
            "Статус: готово."
        ),
    )
    assert sender.messages == [confirmation_message, ready_message]

    assert client.patch(f"{url}/complete", headers=mechanic).status_code == 409
    db.commit()
    BookingNotifications(db, sender, schedule.timezone).work_order_completed(order_id)
    assert sender.messages == [confirmation_message, ready_message]
    saved = db.scalars(select(WorkOrderCompletionNotification)).one()
    assert saved.work_order_id == order_id and saved.processed_at is not None
    assert db.scalars(select(Invoice.work_order_id)).one() == order_id


def test_ineligible_work_orders_do_not_create_ready_events(
    client: TestClient, db: Session, sender: FakeSender, auth_settings: AuthSettings
) -> None:
    actors = seed_actors(db)
    scheduled_booking = seed_booking(
        db, actors, DAY_START, BookingStatus.CONFIRMED, actors.mechanic
    )
    cancelled_booking = seed_booking(
        db, actors, DAY_START + timedelta(hours=1), BookingStatus.CANCELLED, actors.mechanic
    )
    scheduled = WorkOrder(booking=scheduled_booking)
    cancelled = WorkOrder(booking=cancelled_booking, status=WorkOrderStatus.IN_PROGRESS)
    db.add_all([scheduled, cancelled])
    db.commit()
    auth = auth_headers(actors.mechanic, auth_settings)

    for order, expected in ((scheduled, 409), (cancelled, 404)):
        assert (
            client.patch(f"{ORDERS_PATH}/{order.id}/complete", headers=auth).status_code == expected
        )

    assert sender.messages == []
    assert db.scalars(select(WorkOrderCompletionNotification)).all() == []
    assert db.scalars(select(Invoice)).all() == []


def test_ready_event_is_skipped_when_booking_has_since_been_cancelled(db: Session) -> None:
    actors = seed_actors(db)
    booking = seed_booking(db, actors, DAY_START, BookingStatus.CONFIRMED, actors.mechanic)
    order = WorkOrder(booking=booking, status=WorkOrderStatus.DONE, completed_at=DAY_START)
    db.add(order)
    db.flush()
    order_id = order.id
    ensure_invoice(db, order)
    db.add(WorkOrderCompletionNotification(work_order_id=order_id))
    db.commit()
    booking.status = BookingStatus.CANCELLED
    db.commit()

    fake = FakeSender()
    BookingNotifications(db, fake, "Europe/Moscow").work_order_completed(order_id)
    assert fake.messages == []


def test_ready_sender_failure_keeps_invoice_and_logs_without_sensitive_details(
    client: TestClient,
    db: Session,
    sender: FakeSender,
    auth_settings: AuthSettings,
    caplog: pytest.LogCaptureFixture,
) -> None:
    actors = seed_actors(db)
    booking = seed_booking(db, actors, DAY_START, BookingStatus.CONFIRMED, actors.mechanic)
    order = WorkOrder(booking=booking, status=WorkOrderStatus.IN_PROGRESS)
    db.add(order)
    db.flush()
    order_id = order.id
    recipient = actors.owner.email
    auth = auth_headers(actors.mechanic, auth_settings)
    db.commit()
    sender.failure = RuntimeError(f"transport secret=sample-password recipient={recipient}")
    url = f"{ORDERS_PATH}/{order_id}/complete"

    with caplog.at_level(logging.WARNING, logger="app.services.notifications"):
        response = client.patch(url, headers=auth)

    assert response.status_code == 200
    assert response.json()["status"] == "done"
    assert order.status == WorkOrderStatus.DONE
    assert db.scalars(select(Invoice.work_order_id)).one() == order_id
    assert str(order_id) in caplog.text
    assert "sample-password" not in caplog.text
    assert recipient not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)
    assert client.patch(url, headers=auth).status_code == 409
    db.commit()
    BookingNotifications(db, sender, "Europe/Moscow").work_order_completed(order_id)
    assert len(sender.messages) == 1
