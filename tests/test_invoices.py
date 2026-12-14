from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from threading import Barrier
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import Engine, event, inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from test_booking_notifications import FakeSender
from test_booking_notifications import sender as sender
from test_manager_bookings import (
    DAY_START,
    PATH,
    BookingActors,
    auth_headers,
    seed_actors,
    seed_booking,
)
from test_manager_bookings import overlapping_booking_engine as overlapping_booking_engine

from app.core.config import AuthSettings, get_auth_settings
from app.db.session import get_db
from app.main import create_app
from app.models import (
    BookingStatus,
    Invoice,
    InvoiceStatus,
    WorkOrder,
    WorkOrderCompletionNotification,
    WorkOrderStatus,
)
from app.services.invoices import ensure_invoice
from app.services.notifications import EmailMessage, get_notification_sender

ORDERS_PATH = "/mechanic/work-orders"


@pytest.fixture
def job(db: Session) -> tuple[BookingActors, WorkOrder]:
    actors = seed_actors(db)
    actors.service.price = Decimal("9999999999.99")
    booking = seed_booking(db, actors, DAY_START, BookingStatus.CONFIRMED, actors.mechanic)
    order = WorkOrder(booking=booking)
    db.add(order)
    db.commit()
    return actors, order


def test_completion_creates_one_invoice_with_the_booking_snapshot(
    client: TestClient,
    db: Session,
    job: tuple[BookingActors, WorkOrder],
    auth_settings: AuthSettings,
) -> None:
    actors, order = job
    order_id = order.id
    booking_id = order.booking_id
    client_id = actors.owner.id
    manager_auth = auth_headers(actors.manager, auth_settings)
    mechanic_auth = auth_headers(actors.mechanic, auth_settings)
    base = f"{ORDERS_PATH}/{order_id}"

    [before] = client.get(PATH, headers=manager_auth).json()
    assert before["invoice"] is None
    assert client.patch(f"{base}/complete", headers=mechanic_auth).status_code == 409
    assert db.scalar(select(Invoice)) is None

    assert client.patch(f"{base}/start", headers=mechanic_auth).status_code == 200
    actors.service.name = "Изменённая услуга"
    actors.service.price = Decimal("100.01")
    db.commit()
    [before] = client.get(PATH, headers=manager_auth).json()
    assert before["invoice"] is None
    assert db.scalar(select(Invoice)) is None

    response = client.patch(f"{base}/complete", headers=mechanic_auth)
    assert response.status_code == 200
    completed = response.json()
    assert completed["status"] == "done"
    assert completed["completed_at"] == completed["updated_at"]
    assert order.completed_at == order.updated_at
    assert order.completed_at is not None
    invoice = db.scalars(select(Invoice)).one()
    invoice_id = invoice.id
    assert invoice.amount == Decimal("9999999999.99")
    assert invoice.service_name == "Diagnostics"
    assert invoice.status == InvoiceStatus.UNPAID
    assert invoice.created_at >= order.completed_at

    [booking] = client.get(PATH, headers=manager_auth).json()
    assert booking["invoice"] == {
        "id": str(invoice_id),
        "work_order_id": str(order_id),
        "booking_id": str(booking_id),
        "client_id": str(client_id),
        "service_name": "Diagnostics",
        "amount": "9999999999.99",
        "status": "unpaid",
        "created_at": invoice.created_at.isoformat().replace("+00:00", "Z"),
        "paid_at": None,
    }

    actors.service.name = "Новое название"
    actors.service.price = Decimal("2.30")
    db.commit()
    assert client.patch(f"{base}/complete", headers=mechanic_auth).status_code == 409
    assert ensure_invoice(db, order).id == invoice_id
    [after] = client.get(PATH, headers=manager_auth).json()
    assert after["invoice"] == booking["invoice"]
    assert db.scalars(select(Invoice.id)).all() == [invoice_id]


def test_complete_work_requires_the_assigned_mechanic(
    client: TestClient,
    db: Session,
    job: tuple[BookingActors, WorkOrder],
    auth_settings: AuthSettings,
) -> None:
    actors, order = job
    order.status = WorkOrderStatus.IN_PROGRESS
    db.commit()
    url = f"{ORDERS_PATH}/{order.id}/complete"
    assert client.patch(url).status_code == 401
    for user in (actors.owner, actors.manager):
        assert client.patch(url, headers=auth_headers(user, auth_settings)).status_code == 403
    other_auth = auth_headers(actors.other_mechanic, auth_settings)
    assert client.patch(url, headers=other_auth).status_code == 404
    mechanic_auth = auth_headers(actors.mechanic, auth_settings)
    assert (
        client.patch(f"{ORDERS_PATH}/{uuid4()}/complete", headers=mechanic_auth).status_code == 404
    )
    assert order.status == WorkOrderStatus.IN_PROGRESS
    assert db.scalar(select(Invoice)) is None


def test_failed_invoice_rolls_back_completion_and_invoice(
    client: TestClient,
    db: Session,
    job: tuple[BookingActors, WorkOrder],
    auth_settings: AuthSettings,
    monkeypatch: pytest.MonkeyPatch,
    sender: FakeSender,
) -> None:
    actors, order = job
    auth = auth_headers(actors.mechanic, auth_settings)
    base = f"{ORDERS_PATH}/{order.id}"
    assert client.patch(f"{base}/start", headers=auth).status_code == 200
    updated_at = order.updated_at

    def fail_after_insert(session: Session, completed_order: WorkOrder) -> Invoice:
        assert completed_order.status == WorkOrderStatus.DONE
        ensure_invoice(session, completed_order)
        raise RuntimeError("Simulated invoice failure")

    with monkeypatch.context() as patch:
        patch.setattr("app.api.mechanic_work_orders.ensure_invoice", fail_after_insert)
        with pytest.raises(RuntimeError, match="Simulated invoice failure"):
            client.patch(f"{base}/complete", headers=auth)

    assert order.status == WorkOrderStatus.IN_PROGRESS
    assert order.completed_at is None
    assert order.updated_at == updated_at
    assert db.scalar(select(Invoice)) is None
    assert db.scalar(select(WorkOrderCompletionNotification)) is None
    assert sender.messages == []
    assert client.patch(f"{base}/complete", headers=auth).status_code == 200
    assert db.scalars(select(Invoice)).one().work_order_id == order.id
    assert len(sender.messages) == 1


def test_invoice_storage_enforces_unique_work_order(
    db: Session, job: tuple[BookingActors, WorkOrder]
) -> None:
    actors, order = job
    with pytest.raises(ValueError, match="completed work order"):
        ensure_invoice(db, order)
    order.status = WorkOrderStatus.DONE
    invoice = ensure_invoice(db, order)
    db.flush()
    amount = next(
        col for col in inspect(db.connection()).get_columns("invoices") if col["name"] == "amount"
    )
    assert (amount["type"].precision, amount["type"].scale) == (12, 2)

    with pytest.raises(IntegrityError), db.begin_nested():
        db.add(
            Invoice(
                work_order_id=order.id,
                booking_id=order.booking_id,
                client_id=actors.owner.id,
                service_name="Duplicate",
                amount=Decimal("1.01"),
            )
        )
        db.flush()
    assert db.scalars(select(Invoice.id)).all() == [invoice.id]


def test_concurrent_completion_creates_one_invoice_and_notifies_after_commit(
    overlapping_booking_engine: Engine, auth_settings: AuthSettings
) -> None:
    engine = overlapping_booking_engine
    with Session(engine, expire_on_commit=False) as db:
        actors = seed_actors(db)
        booking = seed_booking(db, actors, DAY_START, BookingStatus.CONFIRMED, actors.mechanic)
        order = WorkOrder(booking=booking, status=WorkOrderStatus.IN_PROGRESS)
        db.add(order)
        db.commit()
        order_id = order.id
    auth = auth_headers(actors.mechanic, auth_settings)

    class CommittedStateSender(FakeSender):
        def send(self, message: EmailMessage) -> None:
            with Session(engine) as observer:
                work_order = observer.get(WorkOrder, order_id)
                assert work_order is not None and work_order.status == WorkOrderStatus.DONE
                assert work_order.invoice is not None
                notification = observer.get(WorkOrderCompletionNotification, order_id)
                assert notification is not None and notification.processed_at is not None
            super().send(message)

    fake = CommittedStateSender()

    def override_db() -> Iterator[Session]:
        with Session(engine) as db:
            yield db

    application = create_app()
    application.dependency_overrides[get_db] = override_db
    application.dependency_overrides[get_auth_settings] = lambda: auth_settings
    application.dependency_overrides[get_notification_sender] = lambda: fake
    barrier = Barrier(2, timeout=10)

    def synchronize_completion(connection, cursor, statement, parameters, context, executemany):
        if statement.rstrip().endswith("FOR UPDATE OF bookings") or (
            engine.dialect.name == "sqlite" and statement.startswith("UPDATE work_orders")
        ):
            barrier.wait()

    def complete() -> int:
        with TestClient(application) as test_client:
            return test_client.patch(f"{ORDERS_PATH}/{order_id}/complete", headers=auth).status_code

    event.listen(engine, "before_cursor_execute", synchronize_completion)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            completions = [pool.submit(complete) for _ in range(2)]
            assert sorted(worker.result() for worker in completions) == [200, 409]
    finally:
        event.remove(engine, "before_cursor_execute", synchronize_completion)
    with Session(engine) as db:
        invoice = db.scalars(select(Invoice)).one()
        assert invoice.work_order_id == order_id
        assert invoice.work_order.status == WorkOrderStatus.DONE
    assert len(fake.messages) == 1


def test_invoice_migration_backfills_done_orders_only(
    db: Session, job: tuple[BookingActors, WorkOrder]
) -> None:
    actors, done_order = job
    done_order.status = WorkOrderStatus.DONE
    open_booking = seed_booking(
        db, actors, DAY_START + timedelta(hours=1), BookingStatus.CONFIRMED, actors.mechanic
    )
    db.add(WorkOrder(booking=open_booking, status=WorkOrderStatus.IN_PROGRESS))
    db.flush()
    done_id = done_order.id

    config = Config("alembic.ini")
    config.attributes["connection"] = db.connection()
    command.downgrade(config, "0007")
    assert "invoices" not in inspect(db.connection()).get_table_names()
    command.upgrade(config, "head")
    invoice = db.scalars(select(Invoice)).one()
    assert invoice.work_order_id == done_id
    assert invoice.amount == Decimal("9999999999.99")
    assert invoice.service_name == "Diagnostics"
    assert invoice.status == InvoiceStatus.UNPAID
    assert invoice.paid_at is None
    command.check(config)


def test_openapi_documents_completion_and_manager_invoice(client: TestClient) -> None:
    schema = client.get("/openapi.json").json()
    operation = schema["paths"][f"{ORDERS_PATH}/{{order_id}}/complete"]["patch"]
    assert operation["security"] == [{"HTTPBearer": []}]
    assert {"200", "401", "403", "404", "409", "422"} <= operation["responses"].keys()
    models = schema["components"]["schemas"]
    assert {"$ref": "#/components/schemas/InvoiceResponse"} in models["ManagerBookingResponse"][
        "properties"
    ]["invoice"]["anyOf"]
    assert models["InvoiceResponse"]["properties"]["amount"]["type"] == "string"
