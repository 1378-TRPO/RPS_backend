from datetime import UTC, datetime, time, timedelta
from decimal import Decimal

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session
from test_manager_bookings import DAY_START, PATH, auth_headers, seed_actors, seed_booking

from app.core.config import AuthSettings, BookingScheduleSettings, get_booking_schedule
from app.models import BookingStatus

WORKLOAD_PATH = "/manager/workload"
DAY = "2030-07-12"


def install_schedule(
    client: TestClient,
    opens_at: time,
    closes_at: time,
    *,
    timezone: str = "Europe/Moscow",
    step: int = 30,
) -> None:
    schedule = BookingScheduleSettings(
        _env_file=None,
        timezone=timezone,
        opens_at=opens_at,
        closes_at=closes_at,
        slot_step_minutes=step,
    )
    client.app.dependency_overrides[get_booking_schedule] = lambda: schedule


def interval(start: str, end: str, *, offset: str = "+03:00", day: str = DAY) -> dict[str, str]:
    return {"starts_at": f"{day}T{start}:00{offset}", "ends_at": f"{day}T{end}:00{offset}"}


def test_empty_day_returns_roster_and_configured_working_hours(
    client: TestClient, db: Session, auth_settings: AuthSettings
) -> None:
    actors = seed_actors(db)
    auth = auth_headers(actors.manager, auth_settings)
    install_schedule(client, time(9, 10), time(10, 20), step=25)

    response = client.get(WORKLOAD_PATH, headers=auth, params={"date": DAY})
    assert response.status_code == 200
    expected_mechanics = [
        {"id": str(mechanic.id), "name": mechanic.name, "email": mechanic.email}
        for mechanic in sorted(
            (actors.mechanic, actors.other_mechanic), key=lambda user: user.email
        )
    ]
    assert response.json() == {
        "date": DAY,
        "timezone": "Europe/Moscow",
        "slot_step_minutes": 25,
        "working_hours": interval("09:10", "10:20"),
        "mechanics": expected_mechanics,
        "bookings": [],
        "busy_intervals": [],
        "free_intervals": [
            {
                **interval("09:10", "10:20"),
                "slot_starts": [
                    f"{DAY}T09:10:00+03:00",
                    f"{DAY}T09:35:00+03:00",
                    f"{DAY}T10:00:00+03:00",
                ],
            }
        ],
    }


def test_assigned_and_unassigned_bookings_share_global_capacity(
    client: TestClient, db: Session, auth_settings: AuthSettings
) -> None:
    actors = seed_actors(db)
    idle_mechanic = seed_actors(db).mechanic
    auth = auth_headers(actors.manager, auth_settings)
    install_schedule(client, time(9), time(12, 30))
    unassigned = seed_booking(db, actors, DAY_START + timedelta(hours=11))
    pending = seed_booking(
        db, actors, DAY_START + timedelta(hours=10), BookingStatus.PENDING, actors.other_mechanic
    )
    confirmed = seed_booking(
        db,
        actors,
        DAY_START + timedelta(hours=9, minutes=15),
        BookingStatus.CONFIRMED,
        actors.mechanic,
    )
    seed_booking(db, actors, DAY_START + timedelta(hours=9), BookingStatus.CANCELLED)
    actors.service.name = "Renamed"
    actors.service.price = Decimal("2000.00")
    actors.service.duration_minutes = 75
    db.flush()

    response = client.get(WORKLOAD_PATH, headers=auth, params={"date": DAY})
    assert response.status_code == 200
    workload = response.json()
    assert str(idle_mechanic.id) in {mechanic["id"] for mechanic in workload["mechanics"]}
    assert [
        (booking["id"], booking["mechanic_id"], booking["status"])
        for booking in workload["bookings"]
    ] == [
        (str(confirmed.id), str(actors.mechanic.id), "confirmed"),
        (str(pending.id), str(actors.other_mechanic.id), "pending"),
        (str(unassigned.id), None, "pending"),
    ]
    assert workload["bookings"][0] == {
        **interval("09:15", "10:00"),
        "id": str(confirmed.id),
        "mechanic_id": str(actors.mechanic.id),
        "status": "confirmed",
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
    }
    assert workload["busy_intervals"] == [interval("09:15", "10:45"), interval("11:00", "11:45")]
    assert workload["free_intervals"] == [
        {**interval("09:00", "09:15"), "slot_starts": [f"{DAY}T09:00:00+03:00"]},
        {**interval("10:45", "11:00"), "slot_starts": []},
        {**interval("11:45", "12:30"), "slot_starts": [f"{DAY}T12:00:00+03:00"]},
    ]

    assigned = client.patch(
        f"{PATH}/{unassigned.id}/mechanic",
        headers=auth,
        json={"mechanic_id": str(idle_mechanic.id)},
    )
    assert assigned.status_code == 200
    refreshed = client.get(WORKLOAD_PATH, headers=auth, params={"date": DAY}).json()
    assert refreshed["bookings"][-1]["mechanic_id"] == str(idle_mechanic.id)
    assert refreshed["busy_intervals"] == workload["busy_intervals"]
    assert refreshed["free_intervals"] == workload["free_intervals"]


def test_local_day_excludes_other_bookings_but_respects_carryover(
    client: TestClient, db: Session, auth_settings: AuthSettings
) -> None:
    actors = seed_actors(db)
    auth = auth_headers(actors.manager, auth_settings)
    install_schedule(client, time(0), time(2), timezone="Asia/Yekaterinburg")
    midnight = datetime(2030, 7, 11, 19, tzinfo=UTC)
    seed_booking(db, actors, midnight - timedelta(minutes=60))
    seed_booking(
        db, actors, midnight - timedelta(minutes=15), BookingStatus.CONFIRMED, actors.mechanic
    )
    first = seed_booking(db, actors, midnight + timedelta(minutes=30))
    last = seed_booking(
        db, actors, midnight + timedelta(days=1, minutes=-45), BookingStatus.CONFIRMED
    )
    seed_booking(db, actors, midnight + timedelta(days=1))

    response = client.get(WORKLOAD_PATH, headers=auth, params={"date": DAY})
    assert response.status_code == 200
    workload = response.json()
    assert [booking["id"] for booking in workload["bookings"]] == [str(first.id), str(last.id)]
    assert workload["bookings"][0]["starts_at"] == f"{DAY}T00:30:00+05:00"
    assert workload["bookings"][-1]["ends_at"] == "2030-07-13T00:00:00+05:00"
    assert workload["busy_intervals"] == [interval("00:00", "01:15", offset="+05:00")]
    assert workload["free_intervals"] == [
        {**interval("01:15", "02:00", offset="+05:00"), "slot_starts": [f"{DAY}T01:30:00+05:00"]}
    ]


def test_workload_resolves_a_skipped_opening_minute(
    client: TestClient, db: Session, auth_settings: AuthSettings
) -> None:
    actors = seed_actors(db)
    auth = auth_headers(actors.manager, auth_settings)
    install_schedule(client, time(2, 30), time(3, 40), timezone="Europe/Berlin")
    day = "2024-03-31"

    response = client.get(WORKLOAD_PATH, headers=auth, params={"date": day})
    assert response.status_code == 200
    working = interval("03:00", "03:40", offset="+02:00", day=day)
    assert response.json()["working_hours"] == working
    assert response.json()["free_intervals"] == [
        {**working, "slot_starts": [f"{day}T03:00:00+02:00", f"{day}T03:30:00+02:00"]}
    ]


def test_workload_requires_manager_and_valid_local_date(
    client: TestClient, db: Session, auth_settings: AuthSettings
) -> None:
    actors = seed_actors(db)
    auth = auth_headers(actors.manager, auth_settings)
    assert client.get(WORKLOAD_PATH, params={"date": DAY}).status_code == 401
    for user in (actors.owner, actors.mechanic):
        forbidden = client.get(
            WORKLOAD_PATH, headers=auth_headers(user, auth_settings), params={"date": DAY}
        )
        assert forbidden.status_code == 403
    for params in (
        {},
        {"date": ""},
        {"date": "2030-7-12"},
        {"date": "2030-02-30"},
        {"date": "9999-12-31"},
    ):
        response = client.get(WORKLOAD_PATH, headers=auth, params=params)
        assert response.status_code == 422
        assert response.json()["detail"][0]["loc"] == ["query", "date"]


def test_openapi_documents_manager_workload(client: TestClient) -> None:
    schema = client.get("/openapi.json").json()
    operation = schema["paths"][WORKLOAD_PATH]["get"]
    assert operation["security"] == [{"HTTPBearer": []}]
    assert {"200", "401", "403", "422"} <= operation["responses"].keys()
    [parameter] = operation["parameters"]
    assert parameter["name"] == "date" and parameter["in"] == "query" and parameter["required"]
