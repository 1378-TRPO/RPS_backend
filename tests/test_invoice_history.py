import json
from datetime import timedelta
from decimal import Decimal

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_manager_bookings import DAY_START, BookingActors, auth_headers, seed_actors, seed_booking

from app.core.config import AuthSettings
from app.models import BookingStatus, Invoice, WorkOrder, WorkOrderStatus
from app.services.invoices import ensure_invoice

HISTORY_PATH = "/invoices/me"
SNAPSHOT_NAME = 'Диагностика "тормозов"'


def issue_invoice(
    db: Session,
    actors: BookingActors,
    *,
    booking_hour: int,
    invoice_day: int,
    amount: str,
) -> Invoice:
    actors.service.name = SNAPSHOT_NAME
    actors.service.price = Decimal(amount)
    booking = seed_booking(
        db,
        actors,
        DAY_START + timedelta(hours=booking_hour),
        BookingStatus.CONFIRMED,
        actors.mechanic,
    )
    order = WorkOrder(booking=booking, status=WorkOrderStatus.DONE)
    db.add(order)
    db.flush()
    invoice = ensure_invoice(db, order)
    invoice.created_at = DAY_START + timedelta(days=invoice_day)
    db.flush()
    return invoice


def test_history_lists_only_own_invoices_with_exact_numeric_amounts(
    client: TestClient, db: Session, auth_settings: AuthSettings
) -> None:
    first_client = seed_actors(db)
    second_client = seed_actors(db)
    newest = issue_invoice(db, first_client, booking_hour=0, invoice_day=2, amount="9999999999.99")
    older = issue_invoice(db, first_client, booking_hour=1, invoice_day=1, amount="1250.50")
    tied = issue_invoice(db, first_client, booking_hour=2, invoice_day=2, amount="12.00")
    other = issue_invoice(db, second_client, booking_hour=3, invoice_day=3, amount="750.01")
    first_client.service.name = "Обновлённое название"
    first_client.service.price = Decimal("1.00")
    db.commit()
    first_auth = auth_headers(first_client.owner, auth_settings)

    response = client.get(HISTORY_PATH, headers=first_auth)
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    records = json.loads(response.content, parse_float=Decimal)
    tied_ids = sorted([str(newest.id), str(tied.id)], reverse=True)
    assert [record["id"] for record in records] == [*tied_ids, str(older.id)]

    by_id = {record["id"]: record for record in records}
    for invoice in (newest, older, tied):
        record = by_id[str(invoice.id)]
        assert record == {
            "id": str(invoice.id),
            "booking_id": str(invoice.booking_id),
            "work_order_id": str(invoice.work_order_id),
            "service_name": SNAPSHOT_NAME,
            "amount": invoice.amount,
            "status": "unpaid",
            "created_at": invoice.created_at.isoformat().replace("+00:00", "Z"),
            "paid_at": None,
        }
        assert isinstance(record["amount"], Decimal)
        assert record["amount"].as_tuple().exponent == -2
    assert b'"amount":9999999999.99' in response.content
    assert b'"amount":1250.50' in response.content
    assert b'"amount":12.00' in response.content

    second_auth = auth_headers(second_client.owner, auth_settings)
    second_response = client.get(HISTORY_PATH, headers=second_auth)
    assert second_response.status_code == 200
    assert [item["id"] for item in second_response.json()] == [str(other.id)]
    for field in ("client_id", "user_id"):
        forged = client.get(
            HISTORY_PATH, headers=first_auth, params={field: str(second_client.owner.id)}
        )
        assert forged.status_code == 422
        assert forged.json()["detail"][0]["loc"] == ["query", field]


def test_history_reflects_work_order_completion_and_manager_payment(
    client: TestClient, db: Session, auth_settings: AuthSettings
) -> None:
    actors = seed_actors(db)
    booking = seed_booking(db, actors, DAY_START, BookingStatus.CONFIRMED, actors.mechanic)
    order = WorkOrder(booking=booking, status=WorkOrderStatus.IN_PROGRESS)
    db.add(order)
    db.commit()
    client_auth = auth_headers(actors.owner, auth_settings)
    mechanic_auth = auth_headers(actors.mechanic, auth_settings)
    manager_auth = auth_headers(actors.manager, auth_settings)

    empty = client.get(HISTORY_PATH, headers=client_auth)
    assert empty.status_code == 200
    assert empty.json() == []
    completed = client.patch(f"/mechanic/work-orders/{order.id}/complete", headers=mechanic_auth)
    assert completed.status_code == 200
    invoice = db.scalars(select(Invoice)).one()
    [before] = client.get(HISTORY_PATH, headers=client_auth).json()
    assert before["id"] == str(invoice.id)
    assert before["status"] == "unpaid"
    assert before["paid_at"] is None

    payment = client.patch(f"/manager/invoices/{invoice.id}/mark-paid", headers=manager_auth)
    assert payment.status_code == 200
    [after] = client.get(HISTORY_PATH, headers=client_auth).json()
    assert after == {**before, "status": "paid", "paid_at": payment.json()["paid_at"]}
    assert after["paid_at"].endswith("Z")


def test_invoice_history_is_client_only(
    client: TestClient, db: Session, auth_settings: AuthSettings
) -> None:
    actors = seed_actors(db)
    assert client.get(HISTORY_PATH).status_code == 401
    for staff in (actors.mechanic, actors.manager):
        response = client.get(HISTORY_PATH, headers=auth_headers(staff, auth_settings))
        assert response.status_code == 403


def test_openapi_documents_numeric_client_invoice_amount(client: TestClient) -> None:
    schema = client.get("/openapi.json").json()
    operation = schema["paths"][HISTORY_PATH]["get"]
    assert operation["security"] == [{"HTTPBearer": []}]
    assert not operation.get("parameters")
    assert {"200", "401", "403", "422"} <= operation["responses"].keys()
    response = operation["responses"]["200"]["content"]["application/json"]["schema"]
    assert response["items"] == {"$ref": "#/components/schemas/ClientInvoiceResponse"}
    models = schema["components"]["schemas"]
    assert models["ClientInvoiceResponse"]["properties"]["amount"]["type"] == "number"
    assert "client_id" not in models["ClientInvoiceResponse"]["properties"]
    assert models["InvoiceResponse"]["properties"]["amount"]["type"] == "string"
