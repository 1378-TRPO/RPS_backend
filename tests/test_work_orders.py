from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from decimal import Decimal
from threading import Barrier
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import Engine, event, select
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

from app.core.config import (
    AuthSettings,
    BookingScheduleSettings,
    get_auth_settings,
    get_booking_schedule,
)
from app.db.session import get_db
from app.main import create_app
from app.models import Booking, BookingStatus, WorkOrder, WorkOrderStatus

ORDERS_PATH = "/mechanic/work-orders"
DAY = "2030-07-12"


@pytest.fixture
def actors(db: Session) -> BookingActors:
    return seed_actors(db)


@pytest.fixture
def moscow_schedule(client: TestClient) -> BookingScheduleSettings:
    schedule = BookingScheduleSettings(_env_file=None, timezone="Europe/Moscow")
    client.app.dependency_overrides[get_booking_schedule] = lambda: schedule
    return schedule


@pytest.mark.parametrize("role", [None, "owner", "manager"])
def test_work_order_list_requires_mechanic(
    client: TestClient, actors: BookingActors, auth_settings: AuthSettings, role: str | None
) -> None:
    headers = auth_headers(getattr(actors, role), auth_settings) if role is not None else {}
    assert client.get(ORDERS_PATH, headers=headers).status_code == (401 if role is None else 403)


def test_only_the_assigned_mechanic_can_start_work(
    client: TestClient, db: Session, actors: BookingActors, auth_settings: AuthSettings
) -> None:
    booking = seed_booking(db, actors, DAY_START, BookingStatus.CONFIRMED, actors.mechanic)
    order = WorkOrder(booking=booking)
    db.add(order)
    db.flush()
    url = f"{ORDERS_PATH}/{order.id}/start"
    mechanic_auth = auth_headers(actors.mechanic, auth_settings)

    assert client.patch(url).status_code == 401
    for user in (actors.owner, actors.manager):
        assert client.patch(url, headers=auth_headers(user, auth_settings)).status_code == 403
    assert (
        client.patch(url, headers=auth_headers(actors.other_mechanic, auth_settings)).status_code
        == 404
    )
    assert client.patch(f"{ORDERS_PATH}/{uuid4()}/start", headers=mechanic_auth).status_code == 404

    response = client.patch(url, headers=mechanic_auth)
    assert response.status_code == 200
    assert response.json()["status"] == "in_progress"
    assert response.json()["completed_at"] is None
    assert order.status == WorkOrderStatus.IN_PROGRESS
    assert client.patch(url, headers=mechanic_auth).status_code == 409

    booking.status = BookingStatus.CANCELLED
    db.flush()
    assert client.patch(url, headers=mechanic_auth).status_code == 404


@pytest.mark.parametrize("assignment_first", [True, False])
def test_confirmation_and_assignment_create_one_work_order(
    client: TestClient,
    db: Session,
    actors: BookingActors,
    auth_settings: AuthSettings,
    moscow_schedule: BookingScheduleSettings,
    assignment_first: bool,
) -> None:
    starts_at = datetime.now(ZoneInfo(moscow_schedule.timezone)) + timedelta(days=1)
    booking = seed_booking(db, actors, starts_at)
    auth = auth_headers(actors.manager, auth_settings)
    mechanic_auth = auth_headers(actors.mechanic, auth_settings)
    other_auth = auth_headers(actors.other_mechanic, auth_settings)
    base = f"{PATH}/{booking.id}"
    assignment = {"mechanic_id": str(actors.mechanic.id)}
    response = client.patch(
        f"{base}/comment", headers=auth, json={"manager_comment": "  Проверить шум  "}
    )
    assert response.status_code == 200
    assert response.json()["manager_comment"] == "Проверить шум"

    actions = [(f"{base}/mechanic", {"json": assignment}), (f"{base}/confirm", {})]
    if not assignment_first:
        actions.reverse()
    for index, (url, options) in enumerate(actions):
        response = client.patch(url, headers=auth, **options)
        assert response.status_code == 200
        assert response.json()["manager_comment"] == "Проверить шум"
        orders = list(db.scalars(select(WorkOrder).where(WorkOrder.booking_id == booking.id)))
        assert len(orders) == index

    [order] = orders
    order_id = order.id
    assert order.status == WorkOrderStatus.SCHEDULED
    assert client.patch(f"{base}/confirm", headers=auth).status_code == 409
    assert client.patch(f"{base}/mechanic", headers=auth, json=assignment).status_code == 200
    assert db.scalars(select(WorkOrder.id).where(WorkOrder.booking_id == booking.id)).all() == [
        order_id
    ]

    def list_orders(headers: dict[str, str]) -> list[dict]:
        response = client.get(
            ORDERS_PATH, headers=headers, params={"date": starts_at.date().isoformat()}
        )
        assert response.status_code == 200
        return response.json()

    [own_order] = list_orders(mechanic_auth)
    assert own_order["id"] == str(order_id)
    assert own_order["manager_comment"] == "Проверить шум"
    assert list_orders(other_auth) == []

    response = client.patch(
        f"{base}/mechanic", headers=auth, json={"mechanic_id": str(actors.other_mechanic.id)}
    )
    assert response.status_code == 200
    assert list_orders(mechanic_auth) == []
    [reassigned] = list_orders(other_auth)
    assert reassigned == {**own_order, "mechanic_id": str(actors.other_mechanic.id)}

    response = client.patch(f"{base}/comment", headers=auth, json={"manager_comment": None})
    assert response.status_code == 200
    assert list_orders(other_auth)[0]["manager_comment"] is None

    owner_auth = auth_headers(actors.owner, auth_settings)
    response = client.post(f"/bookings/{booking.id}/cancel", headers=owner_auth)
    assert response.status_code == 200
    assert "manager_comment" not in response.json()
    assert list_orders(other_auth) == []
    assert db.get(WorkOrder, order_id) is not None


def test_work_order_list_uses_local_start_and_booking_snapshot(
    client: TestClient,
    db: Session,
    actors: BookingActors,
    auth_settings: AuthSettings,
    moscow_schedule: BookingScheduleSettings,
) -> None:
    later = seed_booking(
        db, actors, DAY_START + timedelta(hours=5), BookingStatus.CONFIRMED, actors.mechanic
    )
    first = seed_booking(db, actors, DAY_START, BookingStatus.CONFIRMED, actors.mechanic)
    previous = seed_booking(
        db, actors, DAY_START - timedelta(minutes=45), BookingStatus.CONFIRMED, actors.mechanic
    )
    next_day = seed_booking(
        db, actors, DAY_START + timedelta(days=1), BookingStatus.CONFIRMED, actors.mechanic
    )
    other = seed_booking(
        db, actors, DAY_START + timedelta(hours=2), BookingStatus.CONFIRMED, actors.other_mechanic
    )
    seed_booking(db, actors, DAY_START + timedelta(hours=3), BookingStatus.PENDING, actors.mechanic)
    seed_booking(db, actors, DAY_START + timedelta(hours=4), BookingStatus.CONFIRMED)
    db.add_all(WorkOrder(booking=booking) for booking in (later, first, previous, next_day, other))
    actors.service.name = "Renamed"
    actors.service.price = Decimal("2000.00")
    actors.service.duration_minutes = 75
    actors.owner.phone = "+79991234567"
    db.flush()

    auth = auth_headers(actors.mechanic, auth_settings)
    response = client.get(ORDERS_PATH, headers=auth, params={"date": DAY})
    assert response.status_code == 200
    assert [item["booking_id"] for item in response.json()] == [str(first.id), str(later.id)]
    first_item = response.json()[0]
    assert first_item == {
        "id": str(first.work_order.id),
        "booking_id": str(first.id),
        "mechanic_id": str(actors.mechanic.id),
        "client": {"id": str(actors.owner.id), "name": actors.owner.name},
        "vehicle": {
            "id": str(actors.vehicle.id),
            "make": "Toyota",
            "model": "Corolla",
            "year": 2020,
            "plate": "XY 123-Z",
        },
        "service": {
            "id": str(actors.service.id),
            "name": "Diagnostics",
            "price": "1250.50",
            "duration_minutes": 45,
        },
        "starts_at": "2030-07-11T21:00:00Z",
        "ends_at": "2030-07-11T21:45:00Z",
        "status": "scheduled",
        "completed_at": None,
        "manager_comment": None,
        "created_at": first.work_order.created_at.isoformat().replace("+00:00", "Z"),
        "updated_at": first.work_order.updated_at.isoformat().replace("+00:00", "Z"),
    }

    other_auth = auth_headers(actors.other_mechanic, auth_settings)
    response = client.get(ORDERS_PATH, headers=other_auth, params={"date": DAY})
    assert response.status_code == 200
    assert [item["booking_id"] for item in response.json()] == [str(other.id)]
    for day in ("", "2030-07-14"):
        response = client.get(ORDERS_PATH, headers=auth, params={"date": day})
        assert response.status_code == 200
        assert response.json() == []
    for params in (
        {"date": "2030-02-30"},
        {"date": "2030-7-12"},
        {"date": "9999-12-31"},
        {"date": DAY, "mechanic_id": str(actors.other_mechanic.id)},
    ):
        assert client.get(ORDERS_PATH, headers=auth, params=params).status_code == 422


def test_work_order_list_defaults_to_today_at_the_shop(
    client: TestClient,
    db: Session,
    actors: BookingActors,
    auth_settings: AuthSettings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return (DAY_START + timedelta(minutes=1)).astimezone(tz)

    monkeypatch.setattr("app.api.mechanic_work_orders.datetime", FrozenDateTime)
    schedule = BookingScheduleSettings(_env_file=None, timezone="Europe/Moscow")
    client.app.dependency_overrides[get_booking_schedule] = lambda: schedule
    booking = seed_booking(db, actors, DAY_START, BookingStatus.CONFIRMED, actors.mechanic)
    db.add(WorkOrder(booking=booking))
    db.flush()

    assert FrozenDateTime.now(ZoneInfo(schedule.timezone)).date().isoformat() == DAY
    auth = auth_headers(actors.mechanic, auth_settings)
    response = client.get(ORDERS_PATH, headers=auth)
    assert response.status_code == 200
    assert [item["booking_id"] for item in response.json()] == [str(booking.id)]


def test_manager_comment_permissions_and_validation(
    client: TestClient, db: Session, actors: BookingActors, auth_settings: AuthSettings
) -> None:
    booking = seed_booking(db, actors, DAY_START, BookingStatus.CANCELLED)
    url = f"{PATH}/{booking.id}/comment"
    auth = auth_headers(actors.manager, auth_settings)
    payload = {"manager_comment": "Check brakes"}
    assert client.patch(url, json=payload).status_code == 401
    for user in (actors.owner, actors.mechanic):
        assert (
            client.patch(url, headers=auth_headers(user, auth_settings), json=payload).status_code
            == 403
        )
    assert client.patch(url, headers=auth, json=payload).status_code == 409
    assert client.patch(f"{PATH}/{uuid4()}/comment", headers=auth, json=payload).status_code == 404
    for body in (
        {},
        {"manager_comment": " "},
        {"manager_comment": "a" * 1001},
        {"manager_comment": "a\x00b"},
    ):
        assert client.patch(url, headers=auth, json=body).status_code == 422


def test_concurrent_confirmation_and_assignment_create_one_order(
    overlapping_booking_engine: Engine, auth_settings: AuthSettings
) -> None:
    engine = overlapping_booking_engine
    with Session(engine, expire_on_commit=False) as db:
        actors = seed_actors(db)
        booking_id = seed_booking(db, actors, DAY_START).id
        db.commit()
    auth = auth_headers(actors.manager, auth_settings)
    base = f"{PATH}/{booking_id}"

    def override_db():
        with Session(engine) as db:
            yield db

    application = create_app()
    application.dependency_overrides[get_db] = override_db
    application.dependency_overrides[get_auth_settings] = lambda: auth_settings
    updates = Barrier(2, timeout=10)

    def synchronize_updates(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE bookings"):
            updates.wait()

    def patch(action, **options):
        with TestClient(application) as test_client:
            return test_client.patch(f"{base}/{action}", headers=auth, **options)

    event.listen(engine, "before_cursor_execute", synchronize_updates)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            confirmation = pool.submit(patch, "confirm")
            assignment = pool.submit(
                patch, "mechanic", json={"mechanic_id": str(actors.mechanic.id)}
            )
            assert confirmation.result().status_code == assignment.result().status_code == 200
    finally:
        event.remove(engine, "before_cursor_execute", synchronize_updates)
    with Session(engine) as db:
        order = db.scalars(select(WorkOrder).where(WorkOrder.booking_id == booking_id)).one()
        assert order.booking.status == BookingStatus.CONFIRMED
        assert order.booking.mechanic_id == actors.mechanic.id


def test_migration_backfills_only_confirmed_assignments(db: Session, actors: BookingActors) -> None:
    db.flush()
    conn = db.connection()
    config = Config("alembic.ini")
    config.attributes["connection"] = conn
    command.downgrade(config, "0005")
    bookings = Booking.__table__
    legacy_ids = []
    for hour, (status, mechanic_id) in enumerate(
        [
            (BookingStatus.CONFIRMED, actors.mechanic.id),
            (BookingStatus.PENDING, actors.mechanic.id),
            (BookingStatus.CONFIRMED, None),
            (BookingStatus.CANCELLED, actors.mechanic.id),
        ]
    ):
        legacy_id = uuid4()
        legacy_ids.append(legacy_id)
        start = DAY_START + timedelta(hours=hour)
        conn.execute(
            bookings.insert().values(
                id=legacy_id,
                client_id=actors.owner.id,
                vehicle_id=actors.vehicle.id,
                service_id=actors.service.id,
                service_name=actors.service.name,
                service_price=actors.service.price,
                service_duration_minutes=45,
                starts_at=start,
                ends_at=start + timedelta(minutes=45),
                status=status,
                mechanic_id=mechanic_id,
            )
        )
    command.upgrade(config, "head")
    [order] = db.scalars(select(WorkOrder)).all()
    assert isinstance(order.id, UUID)
    assert order.booking_id == legacy_ids[0]
    assert order.status == WorkOrderStatus.SCHEDULED
    assert order.booking.manager_comment is None
    command.check(config)


def test_openapi_documents_work_orders_and_comments(client: TestClient) -> None:
    schema = client.get("/openapi.json").json()
    paths = schema["paths"]
    operation = paths[ORDERS_PATH]["get"]
    assert [parameter["name"] for parameter in operation["parameters"]] == ["date"]
    assert operation["security"] == [{"HTTPBearer": []}]
    assert {"200", "401", "403", "422"} <= operation["responses"].keys()
    operation = paths[f"{ORDERS_PATH}/{{order_id}}/start"]["patch"]
    assert operation["security"] == [{"HTTPBearer": []}]
    assert {"200", "401", "403", "404", "409", "422"} <= operation["responses"].keys()
    operation = paths[f"{PATH}/{{booking_id}}/comment"]["patch"]
    assert operation["security"] == [{"HTTPBearer": []}]
    assert {"200", "401", "403", "404", "409", "422"} <= operation["responses"].keys()
    assert set(schema["components"]["schemas"]["WorkOrderClient"]["properties"]) == {"id", "name"}
