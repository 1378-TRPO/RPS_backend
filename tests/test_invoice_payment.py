from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, event
from sqlalchemy.orm import Session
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
from app.models import BookingStatus, Invoice, InvoiceStatus, WorkOrder, WorkOrderStatus
from app.services.invoices import ensure_invoice

INVOICE_PATH = "/manager/invoices"
FIRST_PAID_AT = datetime(2030, 7, 12, 14, 30, tzinfo=UTC)


def issue_invoice(db: Session) -> tuple[BookingActors, Invoice]:
    actors = seed_actors(db)
    booking = seed_booking(db, actors, DAY_START, BookingStatus.CONFIRMED, actors.mechanic)
    order = WorkOrder(booking=booking, status=WorkOrderStatus.DONE)
    db.add(order)
    db.flush()
    invoice = ensure_invoice(db, order)
    db.commit()
    return actors, invoice


@pytest.fixture
def unpaid_invoice(db: Session) -> tuple[BookingActors, Invoice]:
    return issue_invoice(db)


def test_manager_marks_paid_and_repeats_without_changing_the_invoice(
    client: TestClient,
    unpaid_invoice: tuple[BookingActors, Invoice],
    auth_settings: AuthSettings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actors, invoice = unpaid_invoice
    auth = auth_headers(actors.manager, auth_settings)
    url = f"{INVOICE_PATH}/{invoice.id}/mark-paid"
    [before] = client.get(PATH, headers=auth).json()
    assert before["invoice"]["status"] == "unpaid"
    assert before["invoice"]["paid_at"] is None

    class PaymentClock(datetime):
        current = FIRST_PAID_AT

        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz)

    monkeypatch.setattr("app.services.invoices.datetime", PaymentClock)
    response = client.patch(url, headers=auth)
    assert response.status_code == 200
    paid = response.json()
    assert paid == {
        **before["invoice"],
        "status": "paid",
        "paid_at": "2030-07-12T14:30:00Z",
    }

    PaymentClock.current += timedelta(days=1)
    retried = client.patch(url, headers=auth)
    assert retried.status_code == 200
    assert retried.json() == paid
    assert invoice.status == InvoiceStatus.PAID
    assert invoice.paid_at == FIRST_PAID_AT
    [after] = client.get(PATH, headers=auth).json()
    assert after["invoice"] == paid


def test_only_manager_can_mark_paid_and_missing_invoice_returns_not_found(
    client: TestClient, unpaid_invoice: tuple[BookingActors, Invoice], auth_settings: AuthSettings
) -> None:
    actors, invoice = unpaid_invoice
    url = f"{INVOICE_PATH}/{invoice.id}/mark-paid"
    assert client.patch(url).status_code == 401
    for user in (actors.owner, actors.mechanic):
        assert client.patch(url, headers=auth_headers(user, auth_settings)).status_code == 403
    auth = auth_headers(actors.manager, auth_settings)
    response = client.patch(f"{INVOICE_PATH}/{uuid4()}/mark-paid", headers=auth)
    assert response.status_code == 404
    assert response.json() == {"detail": "Invoice not found"}
    assert invoice.status == InvoiceStatus.UNPAID
    assert invoice.paid_at is None


@pytest.mark.parametrize(
    "body", [{"amount": "1.00"}, {"status": "paid"}, {"paid_at": "2030-07-12T10:00:00Z"}]
)
def test_mark_paid_rejects_fields_in_the_request(
    client: TestClient,
    unpaid_invoice: tuple[BookingActors, Invoice],
    auth_settings: AuthSettings,
    body: dict[str, str],
) -> None:
    actors, invoice = unpaid_invoice
    auth = auth_headers(actors.manager, auth_settings)
    response = client.patch(f"{INVOICE_PATH}/{invoice.id}/mark-paid", headers=auth, json=body)
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", next(iter(body))]
    assert invoice.status == InvoiceStatus.UNPAID
    assert invoice.paid_at is None


def test_concurrent_payment_marks_keep_the_first_timestamp(
    overlapping_booking_engine: Engine,
    auth_settings: AuthSettings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = overlapping_booking_engine
    with Session(engine) as db:
        actors, invoice = issue_invoice(db)
        invoice_id = invoice.id
        auth = auth_headers(actors.manager, auth_settings)

    times = iter((FIRST_PAID_AT, FIRST_PAID_AT + timedelta(seconds=1)))

    class PaymentClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return next(times).astimezone(tz)

    monkeypatch.setattr("app.services.invoices.datetime", PaymentClock)

    def override_db() -> Iterator[Session]:
        with Session(engine) as db:
            yield db

    application = create_app()
    application.dependency_overrides[get_db] = override_db
    application.dependency_overrides[get_auth_settings] = lambda: auth_settings
    barrier = Barrier(2, timeout=10)

    def synchronize_updates(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE invoices"):
            barrier.wait()

    def mark_paid() -> dict:
        with TestClient(application) as test_client:
            result = test_client.patch(f"{INVOICE_PATH}/{invoice_id}/mark-paid", headers=auth)
        assert result.status_code == 200
        return result.json()

    event.listen(engine, "before_cursor_execute", synchronize_updates)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(mark_paid)
            second = pool.submit(mark_paid)
            paid = first.result()
            assert second.result() == paid
    finally:
        event.remove(engine, "before_cursor_execute", synchronize_updates)

    with Session(engine) as db:
        invoice = db.get(Invoice, invoice_id)
        assert invoice is not None
        assert invoice.status == InvoiceStatus.PAID
        assert invoice.paid_at.isoformat().replace("+00:00", "Z") == paid["paid_at"]


def test_openapi_documents_mark_paid(client: TestClient) -> None:
    schema = client.get("/openapi.json").json()
    operation = schema["paths"][f"{INVOICE_PATH}/{{invoice_id}}/mark-paid"]["patch"]
    assert operation["security"] == [{"HTTPBearer": []}]
    assert {"200", "401", "403", "404", "422"} <= operation["responses"].keys()
    response_schema = operation["responses"]["200"]["content"]["application/json"]["schema"]
    assert response_schema["$ref"] == "#/components/schemas/InvoiceResponse"
    assert (
        schema["components"]["schemas"]["MarkInvoicePaidRequest"]["additionalProperties"] is False
    )
