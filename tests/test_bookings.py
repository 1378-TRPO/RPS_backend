from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, delete, event, func, select
from sqlalchemy.orm import Session

from app.core.config import AuthSettings, get_auth_settings
from app.core.tokens import create_access_token
from app.db.session import get_db
from app.main import create_app
from app.models import Booking, BookingStatus, Service, User, UserRole, Vehicle


def make_user(db: Session, role: UserRole = UserRole.CLIENT) -> User:
    user = User(email=f"{uuid4()}@example.com", password_hash="unused", role=role)
    db.add(user)
    db.flush()
    return user


def make_vehicle(db: Session, owner: User) -> Vehicle:
    vehicle = Vehicle(
        client_id=owner.id, make="Toyota", model="Corolla", year=2020, plate="XY 123-Z"
    )
    db.add(vehicle)
    db.flush()
    return vehicle


def make_service(db: Session) -> Service:
    service = Service(name="Diagnostics", price=Decimal("1250.50"), duration_minutes=45)
    db.add(service)
    db.flush()
    return service


def headers(user: User, settings: AuthSettings) -> dict[str, str]:
    token = create_access_token(user.id, user.role, settings)
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def starts_at() -> datetime:
    return (datetime.now(UTC) + timedelta(days=1)).replace(microsecond=123456)


@pytest.fixture
def booking_request(
    db: Session, auth_settings: AuthSettings, starts_at: datetime
) -> tuple[dict[str, str], dict[str, str]]:
    owner = make_user(db)
    vehicle = make_vehicle(db, owner)
    service = make_service(db)
    return headers(owner, auth_settings), {
        "vehicle_id": str(vehicle.id),
        "service_id": str(service.id),
        "starts_at": starts_at.astimezone(timezone(timedelta(hours=3))).isoformat(),
    }


def test_create_list_and_preserve_service_snapshot(
    client: TestClient,
    db: Session,
    auth_settings: AuthSettings,
    booking_request: tuple[dict[str, str], dict[str, str]],
    starts_at: datetime,
) -> None:
    auth, payload = booking_request
    response = client.post("/bookings", headers=auth, json=payload)
    assert response.status_code == 201, response.json()
    booking = response.json()
    assert booking["status"] == "pending"
    assert booking["mechanic_id"] is None
    assert booking["starts_at"] == starts_at.isoformat().replace("+00:00", "Z")
    assert datetime.fromisoformat(booking["ends_at"]) == starts_at + timedelta(minutes=45)
    assert booking["vehicle"]["id"] == payload["vehicle_id"]
    assert booking["vehicle"]["plate"] == "XY 123-Z"
    assert booking["service"] == {
        "id": payload["service_id"],
        "name": "Diagnostics",
        "price": "1250.50",
        "duration_minutes": 45,
    }
    assert booking["created_at"] == booking["updated_at"]
    record = db.get(Booking, UUID(booking["id"]))
    assert record is not None
    assert record.starts_at.tzinfo == UTC
    assert str(record.client_id) == booking["client_id"]
    assert client.get("/bookings/me", headers=auth).json() == [booking]

    other_owner = make_user(db)
    assert client.get("/bookings/me", headers=headers(other_owner, auth_settings)).json() == []

    service = db.get(Service, UUID(payload["service_id"]))
    assert service is not None
    service.name = "New name"
    service.price = Decimal("2000.00")
    service.duration_minutes = 15
    service.is_active = False
    db.commit()
    assert client.get("/bookings/me", headers=auth).json() == [booking]
    assert client.post("/bookings", headers=auth, json=payload).status_code == 404


@pytest.mark.parametrize("role", [None, UserRole.MECHANIC, UserRole.MANAGER])
def test_bookings_are_client_only(
    client: TestClient,
    db: Session,
    auth_settings: AuthSettings,
    booking_request: tuple[dict[str, str], dict[str, str]],
    role: UserRole | None,
) -> None:
    _, payload = booking_request
    auth = headers(make_user(db, role), auth_settings) if role is not None else {}
    expected = 403 if role is not None else 401
    assert client.post("/bookings", headers=auth, json=payload).status_code == expected
    assert client.get("/bookings/me", headers=auth).status_code == expected
    assert db.scalar(select(func.count()).select_from(Booking)) == 0


def test_post_rejects_foreign_vehicle_and_missing_or_inactive_service(
    client: TestClient,
    db: Session,
    booking_request: tuple[dict[str, str], dict[str, str]],
) -> None:
    auth, payload = booking_request
    foreign_car = make_vehicle(db, make_user(db))
    for vehicle_id in (str(foreign_car.id), str(uuid4())):
        response = client.post("/bookings", headers=auth, json=payload | {"vehicle_id": vehicle_id})
        assert response.status_code == 404
        assert response.json() == {"detail": "Vehicle not found"}

    inactive_service = make_service(db)
    inactive_service.is_active = False
    db.flush()
    for service_id in (str(inactive_service.id), str(uuid4())):
        response = client.post("/bookings", headers=auth, json=payload | {"service_id": service_id})
        assert response.status_code == 404
        assert response.json() == {"detail": "Active service not found"}
    assert db.scalar(select(func.count()).select_from(Booking)) == 0


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("client_id", str(UUID(int=1))),
        ("price", "1.00"),
        ("mechanic_id", None),
        ("status", "confirmed"),
        ("service_id", "not-a-uuid"),
        ("vehicle_id", "not-a-uuid"),
        ("starts_at", "2030-07-12T10:00:00"),
        ("starts_at", "2030-07-12T10:00:00+03:99"),
        ("starts_at", "2030-02-30T10:00:00Z"),
        ("starts_at", "2030-07-12"),
        ("starts_at", 1_900_000_000),
        ("starts_at", "9999-12-31T23:59:59Z"),
    ],
)
def test_post_rejects_invalid_input(
    client: TestClient,
    db: Session,
    booking_request: tuple[dict[str, str], dict[str, str]],
    field: str,
    value: object,
) -> None:
    auth, payload = booking_request
    response = client.post("/bookings", headers=auth, json=payload | {field: value})
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", field]
    assert db.scalar(select(func.count()).select_from(Booking)) == 0


def test_post_rejects_elapsed_slot(
    client: TestClient, db: Session, booking_request: tuple[dict[str, str], dict[str, str]]
) -> None:
    auth, payload = booking_request
    past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    response = client.post("/bookings", headers=auth, json=payload | {"starts_at": past})
    assert response.status_code == 409
    assert response.json() == {"detail": "Booking start time has passed"}
    assert db.scalar(select(func.count()).select_from(Booking)) == 0


def test_slot_uses_snapshot_duration_and_cancelled_booking_frees_it(
    client: TestClient,
    db: Session,
    booking_request: tuple[dict[str, str], dict[str, str]],
    starts_at: datetime,
) -> None:
    auth, payload = booking_request
    response = client.post("/bookings", headers=auth, json=payload)
    assert response.status_code == 201
    booking = db.get(Booking, UUID(response.json()["id"]))
    assert booking is not None
    booking.status = BookingStatus.CONFIRMED
    service = db.get(Service, booking.service_id)
    assert service is not None
    service.duration_minutes = 15
    db.commit()

    overlap = payload | {"starts_at": (starts_at + timedelta(minutes=30)).isoformat()}
    adjacent = payload | {"starts_at": (starts_at + timedelta(minutes=45)).isoformat()}
    assert client.post("/bookings", headers=auth, json=overlap).status_code == 409
    assert client.post("/bookings", headers=auth, json=adjacent).status_code == 201
    booking.status = BookingStatus.CANCELLED
    db.commit()
    assert client.post("/bookings", headers=auth, json=overlap).status_code == 201
    listed = client.get("/bookings/me", headers=auth).json()
    assert [item["status"] for item in listed] == ["cancelled", "pending", "pending"]


@pytest.fixture
def booking_race_engine(engine: Engine, tmp_path: Path) -> Iterator[Engine]:
    if engine.dialect.name == "postgresql":
        yield engine
        return

    file_engine = create_engine(f"sqlite:///{tmp_path / 'booking_race.db'}")
    try:
        with file_engine.begin() as connection:
            config = Config("alembic.ini")
            config.attributes["connection"] = connection
            command.upgrade(config, "head")
        yield file_engine
    finally:
        file_engine.dispose()


@pytest.mark.parametrize("offset_minutes", [0, 15])
def test_overlapping_requests_have_one_winner(
    booking_race_engine: Engine,
    auth_settings: AuthSettings,
    starts_at: datetime,
    offset_minutes: int,
) -> None:
    engine = booking_race_engine
    with Session(engine, expire_on_commit=False) as db:
        owners = [make_user(db), make_user(db)]
        vehicles = [make_vehicle(db, owner) for owner in owners]
        services = [make_service(db), make_service(db)]
        db.commit()
    owner_ids = [owner.id for owner in owners]

    def override_db() -> Iterator[Session]:
        with Session(engine) as db:
            yield db

    application = create_app()
    application.dependency_overrides[get_db] = override_db
    application.dependency_overrides[get_auth_settings] = lambda: auth_settings
    both_writing = Barrier(2, timeout=10)

    def synchronize_insert(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO bookings"):
            both_writing.wait()

    def post(index: int) -> int:
        start = starts_at + timedelta(minutes=offset_minutes * index)
        start = start.astimezone(timezone(timedelta(hours=3 * index)))
        with TestClient(application) as test_client:
            response = test_client.post(
                "/bookings",
                headers=headers(owners[index], auth_settings),
                json={
                    "vehicle_id": str(vehicles[index].id),
                    "service_id": str(services[index].id),
                    "starts_at": start.isoformat(),
                },
            )
        return response.status_code

    event.listen(engine, "before_cursor_execute", synchronize_insert)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            assert sorted(pool.map(post, range(2))) == [201, 409]
        with Session(engine) as db:
            bookings = db.scalars(select(Booking).where(Booking.client_id.in_(owner_ids))).all()
            assert len(bookings) == 1
            assert bookings[0].status == BookingStatus.PENDING
    finally:
        event.remove(engine, "before_cursor_execute", synchronize_insert)
        with Session(engine) as db:
            db.execute(delete(Booking).where(Booking.client_id.in_(owner_ids)))
            db.execute(delete(Vehicle).where(Vehicle.client_id.in_(owner_ids)))
            db.execute(delete(Service).where(Service.id.in_([service.id for service in services])))
            db.execute(delete(User).where(User.id.in_(owner_ids)))
            db.commit()


def test_openapi_documents_booking_operations(client: TestClient) -> None:
    schema = client.get("/openapi.json").json()
    post = schema["paths"]["/bookings"]["post"]
    get = schema["paths"]["/bookings/me"]["get"]
    assert post["security"] == get["security"] == [{"HTTPBearer": []}]
    assert {"201", "401", "403", "404", "409", "422"} <= post["responses"].keys()
    assert {"200", "401", "403"} <= get["responses"].keys()
    models = schema["components"]["schemas"]
    assert set(models["BookingCreate"]["required"]) == {"vehicle_id", "service_id", "starts_at"}
    assert not models["BookingCreate"]["additionalProperties"]
    assert models["BookingCreate"]["properties"]["starts_at"]["format"] == "date-time"
    assert models["BookingServiceSnapshot"]["properties"]["price"]["type"] == "string"
