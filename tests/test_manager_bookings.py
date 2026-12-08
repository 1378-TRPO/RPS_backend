from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateSchema, DropSchema

from app.core.config import (
    AuthSettings,
    BookingScheduleSettings,
    get_auth_settings,
    get_booking_schedule,
)
from app.core.tokens import create_access_token
from app.db.session import get_db
from app.main import create_app
from app.models import Booking, BookingStatus, Service, User, UserRole, Vehicle

PATH = "/manager/bookings"
DAY_START = datetime(2030, 7, 11, 21, tzinfo=UTC)


@dataclass
class BookingActors:
    manager: User
    owner: User
    mechanic: User
    other_mechanic: User
    vehicle: Vehicle
    service: Service


def seed_actors(db: Session) -> BookingActors:
    manager, owner, mechanic, other_mechanic = [
        User(email=f"{uuid4()}@example.com", name=role.value, password_hash="unused", role=role)
        for role in (UserRole.MANAGER, UserRole.CLIENT, UserRole.MECHANIC, UserRole.MECHANIC)
    ]
    db.add_all([manager, owner, mechanic, other_mechanic])
    db.flush()
    vehicle = Vehicle(
        client_id=owner.id, make="Toyota", model="Corolla", year=2020, plate="XY 123-Z"
    )
    service = Service(name="Diagnostics", price=Decimal("1250.50"), duration_minutes=45)
    db.add_all([vehicle, service])
    db.flush()
    return BookingActors(manager, owner, mechanic, other_mechanic, vehicle, service)


def seed_booking(
    db: Session,
    actors: BookingActors,
    starts_at: datetime,
    status: BookingStatus = BookingStatus.PENDING,
    mechanic: User | None = None,
) -> Booking:
    service = actors.service
    booking = Booking(
        client_id=actors.owner.id,
        vehicle_id=actors.vehicle.id,
        service_id=service.id,
        service_name=service.name,
        service_price=service.price,
        service_duration_minutes=service.duration_minutes,
        starts_at=starts_at,
        ends_at=starts_at + timedelta(minutes=service.duration_minutes),
        status=status,
        mechanic_id=mechanic.id if mechanic is not None else None,
    )
    db.add(booking)
    db.flush()
    return booking


def auth_headers(user: User, settings: AuthSettings) -> dict[str, str]:
    token = create_access_token(user.id, user.role, settings)
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def actors(db: Session) -> BookingActors:
    return seed_actors(db)


@pytest.fixture
def manager_headers(actors: BookingActors, auth_settings: AuthSettings) -> dict[str, str]:
    return auth_headers(actors.manager, auth_settings)


@pytest.mark.parametrize("role", [None, UserRole.CLIENT, UserRole.MECHANIC])
def test_manager_routes_require_manager(
    client: TestClient, actors: BookingActors, auth_settings: AuthSettings, role: UserRole | None
) -> None:
    users = {UserRole.CLIENT: actors.owner, UserRole.MECHANIC: actors.mechanic}
    auth = auth_headers(users[role], auth_settings) if role is not None else {}
    expected = 401 if role is None else 403
    booking_id = uuid4()
    assert client.get(PATH, headers=auth).status_code == expected
    assert client.get(f"{PATH}/mechanics", headers=auth).status_code == expected
    assert client.patch(f"{PATH}/{booking_id}/confirm", headers=auth).status_code == expected
    assert (
        client.patch(
            f"{PATH}/{booking_id}/mechanic",
            headers=auth,
            json={"mechanic_id": str(actors.mechanic.id)},
        ).status_code
        == expected
    )


def test_list_bookings_filters_local_date_and_status_and_returns_minimal_fields(
    client: TestClient, db: Session, actors: BookingActors, manager_headers: dict[str, str]
) -> None:
    schedule = BookingScheduleSettings(_env_file=None, timezone="Europe/Moscow")
    client.app.dependency_overrides[get_booking_schedule] = lambda: schedule
    previous = seed_booking(db, actors, DAY_START - timedelta(minutes=45))
    confirmed = seed_booking(db, actors, DAY_START, BookingStatus.CONFIRMED, actors.mechanic)
    pending = seed_booking(db, actors, DAY_START + timedelta(minutes=45))
    next_day = seed_booking(db, actors, DAY_START + timedelta(days=1), BookingStatus.CONFIRMED)
    actors.service.name = "Renamed"
    actors.service.price = Decimal("2000.00")
    actors.service.duration_minutes = 75
    db.flush()

    all_bookings = client.get(PATH, headers=manager_headers)
    assert all_bookings.status_code == 200
    assert [item["id"] for item in all_bookings.json()] == [
        str(booking.id) for booking in (previous, confirmed, pending, next_day)
    ]
    day_bookings = client.get(PATH, headers=manager_headers, params={"date": "2030-07-12"})
    assert day_bookings.status_code == 200
    assert [item["id"] for item in day_bookings.json()] == [str(confirmed.id), str(pending.id)]

    response = client.get(
        PATH, headers=manager_headers, params={"date": "2030-07-12", "status": "confirmed"}
    )
    assert response.status_code == 200
    assert response.json() == [
        {
            "id": str(confirmed.id),
            "client": {
                "id": str(actors.owner.id),
                "name": actors.owner.name,
                "email": actors.owner.email,
            },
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
            "status": "confirmed",
            "manager_comment": None,
            "invoice": None,
            "mechanic": {
                "id": str(actors.mechanic.id),
                "name": actors.mechanic.name,
                "email": actors.mechanic.email,
            },
        }
    ]
    for params, field in (
        ({"date": "2030-02-30"}, "date"),
        ({"status": "complete"}, "status"),
    ):
        invalid = client.get(PATH, headers=manager_headers, params=params)
        assert invalid.status_code == 422
        assert invalid.json()["detail"][0]["loc"] == ["query", field]


def test_list_candidates_uses_only_mechanic_users(
    client: TestClient, actors: BookingActors, manager_headers: dict[str, str]
) -> None:
    response = client.get(f"{PATH}/mechanics", headers=manager_headers)
    assert response.status_code == 200
    assert response.json() == [
        {"id": str(mechanic.id), "name": mechanic.name, "email": mechanic.email}
        for mechanic in sorted(
            (actors.mechanic, actors.other_mechanic), key=lambda user: user.email
        )
    ]


def test_manager_confirms_and_reassigns_without_losing_status(
    client: TestClient,
    db: Session,
    actors: BookingActors,
    auth_settings: AuthSettings,
    manager_headers: dict[str, str],
) -> None:
    booking = seed_booking(db, actors, DAY_START)
    base = f"{PATH}/{booking.id}"
    assigned = client.patch(
        f"{base}/mechanic",
        headers=manager_headers,
        json={"mechanic_id": str(actors.mechanic.id)},
    )
    assert assigned.status_code == 200
    assert assigned.json()["status"] == "pending"
    assert assigned.json()["mechanic"]["id"] == str(actors.mechanic.id)

    confirmed = client.patch(f"{base}/confirm", headers=manager_headers)
    assert confirmed.status_code == 200
    assert confirmed.json()["status"] == "confirmed"
    assert confirmed.json()["mechanic"] == assigned.json()["mechanic"]
    repeated_confirm = client.patch(f"{base}/confirm", headers=manager_headers)
    assert repeated_confirm.status_code == 409

    assignment = {"mechanic_id": str(actors.other_mechanic.id)}
    reassigned = client.patch(f"{base}/mechanic", headers=manager_headers, json=assignment)
    assert reassigned.status_code == 200
    assert reassigned.json()["status"] == "confirmed"
    assert reassigned.json()["mechanic"]["id"] == assignment["mechanic_id"]
    marker = datetime(2020, 1, 1, tzinfo=UTC)
    booking.updated_at = marker
    db.flush()
    retried = client.patch(f"{base}/mechanic", headers=manager_headers, json=assignment)
    assert retried.status_code == 200
    assert retried.json() == reassigned.json()
    db.refresh(booking)
    assert booking.updated_at == marker

    owned = client.get("/bookings/me", headers=auth_headers(actors.owner, auth_settings)).json()
    assert [(item["status"], item["mechanic_id"]) for item in owned] == [
        ("confirmed", assignment["mechanic_id"])
    ]


def test_manager_rejects_cancelled_unknown_and_invalid_assignments(
    client: TestClient, db: Session, actors: BookingActors, manager_headers: dict[str, str]
) -> None:
    cancelled = seed_booking(db, actors, DAY_START, BookingStatus.CANCELLED, actors.mechanic)
    pending = seed_booking(db, actors, DAY_START + timedelta(hours=1))
    valid_mechanic = {"mechanic_id": str(actors.other_mechanic.id)}
    assert (
        client.patch(f"{PATH}/{cancelled.id}/confirm", headers=manager_headers).status_code == 409
    )
    rejected = client.patch(
        f"{PATH}/{cancelled.id}/mechanic", headers=manager_headers, json=valid_mechanic
    )
    assert rejected.status_code == 409
    db.refresh(cancelled)
    assert cancelled.status == BookingStatus.CANCELLED
    assert cancelled.mechanic_id == actors.mechanic.id

    unknown = uuid4()
    assert client.patch(f"{PATH}/{unknown}/confirm", headers=manager_headers).status_code == 404
    unmatched = client.patch(
        f"{PATH}/{unknown}/mechanic", headers=manager_headers, json=valid_mechanic
    )
    assert unmatched.status_code == 404
    assert unmatched.json() == {"detail": "Booking not found"}

    for mechanic_id in (str(uuid4()), str(actors.owner.id), str(actors.manager.id)):
        invalid = client.patch(
            f"{PATH}/{pending.id}/mechanic",
            headers=manager_headers,
            json={"mechanic_id": mechanic_id},
        )
        assert invalid.status_code == 404
        assert invalid.json() == {"detail": "Mechanic not found"}
    for payload in (
        {"mechanic_id": "not-a-uuid"},
        valid_mechanic | {"email": "spoof@example.com", "role": "mechanic"},
    ):
        invalid = client.patch(
            f"{PATH}/{pending.id}/mechanic", headers=manager_headers, json=payload
        )
        assert invalid.status_code == 422
    malformed = client.patch(f"{PATH}/not-a-uuid/confirm", headers=manager_headers)
    assert malformed.status_code == 422
    db.refresh(pending)
    assert pending.mechanic_id is None
    assert pending.status == BookingStatus.PENDING


@pytest.fixture
def overlapping_booking_engine(engine: Engine, tmp_path: Path) -> Iterator[Engine]:
    # Keep the application calendar intact. In this isolated database layout, allow
    # overlapping rows to exercise the separate per-mechanic invariant.
    pg_schema = None
    if engine.dialect.name == "postgresql":
        pg_schema = f"manager_bookings_{uuid4().hex}"
        with engine.begin() as connection:
            connection.execute(CreateSchema(pg_schema))
        overlap_engine = create_engine(
            engine.url, connect_args={"options": f"-csearch_path={pg_schema}"}
        )
    else:
        overlap_engine = create_engine(f"sqlite:///{tmp_path / 'manager_booking_race.db'}")

    try:
        with overlap_engine.begin() as connection:
            config = Config("alembic.ini")
            config.attributes["connection"] = connection
            command.upgrade(config, "head")
            if pg_schema is not None:
                connection.exec_driver_sql(
                    "ALTER TABLE bookings DROP CONSTRAINT bookings_slot_overlap"
                )
            else:
                connection.exec_driver_sql("DROP TRIGGER bookings_slot_insert")
                connection.exec_driver_sql("DROP TRIGGER bookings_slot_update")
        yield overlap_engine
    finally:
        overlap_engine.dispose()
        if pg_schema is not None:
            with engine.begin() as connection:
                connection.execute(DropSchema(pg_schema, cascade=True))


def test_parallel_assignments_of_overlapping_bookings_have_one_winner(
    overlapping_booking_engine: Engine, auth_settings: AuthSettings
) -> None:
    engine = overlapping_booking_engine
    start = datetime.now(UTC) + timedelta(days=1)
    with Session(engine, expire_on_commit=False) as db:
        actors = seed_actors(db)
        first = seed_booking(db, actors, start)
        second = seed_booking(
            db,
            actors,
            start + timedelta(minutes=30),
            BookingStatus.CONFIRMED,
            actors.other_mechanic,
        )
        # A reduced catalog duration must not shrink existing bookings' intervals.
        actors.service.duration_minutes = 15
        db.commit()
    initial = {first.id: None, second.id: actors.other_mechanic.id}
    initial_status = {first.id: BookingStatus.PENDING, second.id: BookingStatus.CONFIRMED}
    initial_updated = {first.id: first.updated_at, second.id: second.updated_at}
    auth = auth_headers(actors.manager, auth_settings)
    assignment = {"mechanic_id": str(actors.mechanic.id)}

    def override_db() -> Iterator[Session]:
        with Session(engine) as db:
            yield db

    application = create_app()
    application.dependency_overrides[get_db] = override_db
    application.dependency_overrides[get_auth_settings] = lambda: auth_settings
    both_assigning = Barrier(2, timeout=10)

    def synchronize_assignments(connection, cursor, statement, parameters, context, executemany):
        if (engine.dialect.name == "postgresql" and statement.rstrip().endswith("FOR UPDATE")) or (
            engine.dialect.name == "sqlite" and statement.startswith("UPDATE bookings")
        ):
            both_assigning.wait()

    def assign(booking_id):
        with TestClient(application) as test_client:
            return test_client.patch(f"{PATH}/{booking_id}/mechanic", headers=auth, json=assignment)

    event.listen(engine, "before_cursor_execute", synchronize_assignments)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = dict(zip(initial, pool.map(assign, initial), strict=True))
    finally:
        event.remove(engine, "before_cursor_execute", synchronize_assignments)

    assert sorted(response.status_code for response in responses.values()) == [200, 409]
    loser = next(
        booking_id for booking_id, response in responses.items() if response.status_code == 409
    )
    winner = next(
        booking_id for booking_id, response in responses.items() if response.status_code == 200
    )
    assert responses[loser].json() == {"detail": "Mechanic already has an overlapping booking"}
    with Session(engine) as db:
        unchanged = db.get(Booking, loser)
        assigned = db.get(Booking, winner)
        assert unchanged is not None and assigned is not None
        assert unchanged.mechanic_id == initial[loser]
        assert unchanged.updated_at == initial_updated[loser]
        assert unchanged.status == initial_status[loser]
        assert assigned.mechanic_id == actors.mechanic.id
        assert assigned.status == initial_status[winner]

    with TestClient(application) as test_client:
        cancelled = test_client.post(
            f"/bookings/{winner}/cancel", headers=auth_headers(actors.owner, auth_settings)
        )
        assert cancelled.status_code == 200
    assert assign(loser).status_code == 200


def test_openapi_documents_manager_bookings(client: TestClient) -> None:
    schema = client.get("/openapi.json").json()
    paths = schema["paths"]
    for path, method in (
        (PATH, "get"),
        (f"{PATH}/mechanics", "get"),
        (f"{PATH}/{{booking_id}}/confirm", "patch"),
        (f"{PATH}/{{booking_id}}/mechanic", "patch"),
    ):
        operation = paths[path][method]
        assert operation["security"] == [{"HTTPBearer": []}]
        assert {"200", "401", "403"} <= operation["responses"].keys()
    filters = paths[PATH]["get"]["parameters"]
    assert {parameter["name"] for parameter in filters} == {"date", "status"}
    body = schema["components"]["schemas"]["MechanicAssignment"]
    assert body["required"] == ["mechanic_id"]
    assert body["additionalProperties"] is False
