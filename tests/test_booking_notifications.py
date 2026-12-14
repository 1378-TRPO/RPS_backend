import logging
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal
from threading import Barrier
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, event, select
from sqlalchemy.orm import Session
from test_manager_bookings import DAY_START, PATH, auth_headers, seed_actors, seed_booking
from test_manager_bookings import overlapping_booking_engine as overlapping_booking_engine

from app.core.config import (
    AuthSettings,
    BookingScheduleSettings,
    get_auth_settings,
    get_booking_schedule,
)
from app.db.session import get_db
from app.main import create_app
from app.models import Booking, BookingConfirmationNotification, BookingStatus
from app.services.notifications import (
    BookingNotifications,
    EmailMessage,
    get_notification_sender,
    render_booking_confirmation,
)


@dataclass
class FakeSender:
    messages: list[EmailMessage] = field(default_factory=list)
    failure: Exception | None = None

    def send(self, message: EmailMessage) -> None:
        self.messages.append(message)
        if self.failure is not None:
            raise self.failure


@pytest.fixture
def sender(client: TestClient) -> FakeSender:
    fake = FakeSender()
    client.app.dependency_overrides[get_notification_sender] = lambda: fake
    return fake


def test_confirmation_email_uses_booking_snapshot_and_local_intervals(db: Session) -> None:
    actors = seed_actors(db)
    booking = seed_booking(db, actors, DAY_START - timedelta(minutes=15))
    actors.service.name = "Услуга после изменения каталога"
    actors.service.price = Decimal("1.00")
    actors.service.duration_minutes = 15
    db.flush()

    assert render_booking_confirmation(booking, ZoneInfo("Europe/Moscow")) == EmailMessage(
        recipient=actors.owner.email,
        subject="Запись на обслуживание подтверждена",
        body=(
            "Ваша запись на обслуживание подтверждена.\n\n"
            "Услуга: Diagnostics\n"
            "Стоимость на момент записи: 1250.50\n"
            "Длительность услуги: 45 мин.\n"
            "Автомобиль: Toyota Corolla, 2020 г.\n"
            "Время визита (Europe/Moscow): 11.07.2030 23:45 +0300 — 12.07.2030 00:30 +0300\n"
            "Статус: подтверждена."
        ),
    )


def test_manager_confirmation_calls_sender_once(
    client: TestClient, db: Session, sender: FakeSender, auth_settings: AuthSettings
) -> None:
    actors = seed_actors(db)
    booking_id = seed_booking(db, actors, DAY_START).id
    schedule = BookingScheduleSettings(_env_file=None, timezone="Asia/Yekaterinburg")
    client.app.dependency_overrides[get_booking_schedule] = lambda: schedule
    auth = auth_headers(actors.manager, auth_settings)
    url = f"{PATH}/{booking_id}/confirm"

    response = client.patch(url, headers=auth)
    assert response.status_code == 200
    assert response.json()["status"] == "confirmed"
    [message] = sender.messages
    assert message.recipient == actors.owner.email
    assert "12.07.2030 02:00 +0500 — 12.07.2030 02:45 +0500" in message.body
    assert client.patch(url, headers=auth).status_code == 409
    db.commit()
    BookingNotifications(db, sender, schedule.timezone).booking_confirmed(booking_id)
    assert sender.messages == [message]
    saved = db.scalars(select(BookingConfirmationNotification)).one()
    assert saved.booking_id == booking_id and saved.processed_at is not None


def test_invalid_confirmations_do_not_create_notifications(
    client: TestClient, db: Session, sender: FakeSender, auth_settings: AuthSettings
) -> None:
    actors = seed_actors(db)
    another_client = seed_actors(db).owner
    pending = seed_booking(db, actors, DAY_START)
    cancelled = seed_booking(
        db, actors, DAY_START + timedelta(hours=1), status=BookingStatus.CANCELLED
    )
    confirmed = seed_booking(
        db, actors, DAY_START + timedelta(hours=2), status=BookingStatus.CONFIRMED
    )
    auth = auth_headers(actors.manager, auth_settings)

    for booking in (cancelled, confirmed):
        assert client.patch(f"{PATH}/{booking.id}/confirm", headers=auth).status_code == 409
    assert client.patch(f"{PATH}/{uuid4()}/confirm", headers=auth).status_code == 404
    for user in (actors.owner, another_client, actors.mechanic):
        user_auth = auth_headers(user, auth_settings)
        assert client.patch(f"{PATH}/{pending.id}/confirm", headers=user_auth).status_code == 403
    assert client.patch(f"{PATH}/{pending.id}/confirm").status_code == 401
    assert pending.status == BookingStatus.PENDING

    confirmed_id = confirmed.id
    db.commit()
    BookingNotifications(db, sender, "Europe/Moscow").booking_confirmed(confirmed_id)
    assert sender.messages == []
    assert db.scalars(select(BookingConfirmationNotification)).all() == []


def test_processing_skips_a_booking_cancelled_after_the_event_was_recorded(
    db: Session,
) -> None:
    actors = seed_actors(db)
    booking = seed_booking(db, actors, DAY_START, status=BookingStatus.CONFIRMED)
    booking_id = booking.id
    db.add(BookingConfirmationNotification(booking_id=booking_id))
    db.commit()
    booking.status = BookingStatus.CANCELLED
    db.commit()

    sender = FakeSender()
    BookingNotifications(db, sender, "Europe/Moscow").booking_confirmed(booking_id)
    assert sender.messages == []


def test_sender_failure_keeps_confirmation_and_logs_no_transport_details(
    client: TestClient,
    db: Session,
    sender: FakeSender,
    auth_settings: AuthSettings,
    caplog: pytest.LogCaptureFixture,
) -> None:
    actors = seed_actors(db)
    booking_id = seed_booking(db, actors, DAY_START).id
    auth = auth_headers(actors.manager, auth_settings)
    recipient = actors.owner.email
    url = f"{PATH}/{booking_id}/confirm"
    sender.failure = RuntimeError(f"transport password=sample-secret recipient={recipient}")

    with caplog.at_level(logging.WARNING, logger="app.services.notifications"):
        response = client.patch(url, headers=auth)
    assert response.status_code == 200
    assert response.json()["status"] == "confirmed"
    assert db.get(Booking, booking_id).status == BookingStatus.CONFIRMED
    assert str(booking_id) in caplog.text
    assert "sample-secret" not in caplog.text
    assert recipient not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)
    assert client.patch(url, headers=auth).status_code == 409
    db.commit()
    BookingNotifications(db, sender, "Europe/Moscow").booking_confirmed(booking_id)
    assert len(sender.messages) == 1


def test_confirmation_commit_failure_does_not_invoke_sender(
    client: TestClient, db: Session, sender: FakeSender, auth_settings: AuthSettings
) -> None:
    actors = seed_actors(db)
    booking_id = seed_booking(db, actors, DAY_START).id
    auth = auth_headers(actors.manager, auth_settings)
    db.commit()

    def fail_commit(session: Session) -> None:
        raise RuntimeError("Simulated booking commit failure")

    event.listen(db, "before_commit", fail_commit)
    try:
        with pytest.raises(RuntimeError, match="Simulated booking commit failure"):
            client.patch(f"{PATH}/{booking_id}/confirm", headers=auth)
    finally:
        event.remove(db, "before_commit", fail_commit)
        db.rollback()

    assert sender.messages == []
    assert db.get(Booking, booking_id).status == BookingStatus.PENDING
    assert db.get(BookingConfirmationNotification, booking_id) is None


def test_concurrent_confirmation_sends_only_after_commit(
    overlapping_booking_engine: Engine, auth_settings: AuthSettings
) -> None:
    engine = overlapping_booking_engine
    with Session(engine) as db:
        actors = seed_actors(db)
        booking_id = seed_booking(db, actors, DAY_START, mechanic=actors.mechanic).id
        auth = auth_headers(actors.manager, auth_settings)
        db.commit()

    class CommittedStateSender(FakeSender):
        def send(self, message: EmailMessage) -> None:
            with Session(engine) as observer:
                booking = observer.get(Booking, booking_id)
                assert booking is not None and booking.status == BookingStatus.CONFIRMED
                assert booking.work_order is not None
                notification = observer.get(BookingConfirmationNotification, booking_id)
                assert notification is not None and notification.processed_at is not None
            super().send(message)

    sender = CommittedStateSender()
    application = create_app()

    def override_db() -> Iterator[Session]:
        with Session(engine) as db:
            yield db

    application.dependency_overrides[get_db] = override_db
    application.dependency_overrides[get_auth_settings] = lambda: auth_settings
    application.dependency_overrides[get_notification_sender] = lambda: sender
    barrier = Barrier(2, timeout=10)

    def synchronize_updates(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE bookings"):
            barrier.wait()

    def confirm() -> int:
        with TestClient(application) as test_client:
            result = test_client.patch(f"{PATH}/{booking_id}/confirm", headers=auth)
        return result.status_code

    event.listen(engine, "before_cursor_execute", synchronize_updates)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            confirmations = [pool.submit(confirm) for _ in range(2)]
            assert sorted(worker.result() for worker in confirmations) == [200, 409]
    finally:
        event.remove(engine, "before_cursor_execute", synchronize_updates)
    assert len(sender.messages) == 1
