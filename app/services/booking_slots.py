from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import column, select, values
from sqlalchemy.orm import Session, aliased
from sqlalchemy.sql import ColumnElement
from sqlalchemy.sql.selectable import Exists

from app.core.config import BookingScheduleSettings
from app.models import Booking, BookingStatus
from app.models.booking import UTCDateTime
from app.schemas.booking import BookingSlot

ACTIVE_BOOKING_STATUSES = (BookingStatus.PENDING, BookingStatus.CONFIRMED)


def has_booking_conflict(
    starts_at: datetime | ColumnElement[datetime],
    ends_at: datetime | ColumnElement[datetime],
    *,
    mechanic_id: UUID | None = None,
    exclude_booking_id: UUID | None = None,
) -> Exists:
    existing = aliased(Booking)
    statement = select(existing.id).where(
        existing.status.in_(ACTIVE_BOOKING_STATUSES),
        existing.starts_at < ends_at,
        existing.ends_at > starts_at,
    )
    if mechanic_id is not None:
        statement = statement.where(existing.mechanic_id == mechanic_id)
    if exclude_booking_id is not None:
        statement = statement.where(existing.id != exclude_booking_id)
    return statement.exists()


def booking_slot_starts(
    day: date, schedule: BookingScheduleSettings, zone: ZoneInfo
) -> Iterator[datetime]:
    opening = datetime.combine(day, schedule.opens_at)
    closing = datetime.combine(day, schedule.closes_at)
    window_minutes = (closing - opening) // timedelta(minutes=1)
    for offset in range(0, window_minutes, schedule.slot_step_minutes):
        local_start = opening + timedelta(minutes=offset)
        starts_at = local_start.replace(tzinfo=zone).astimezone(UTC)
        if starts_at.astimezone(zone).replace(tzinfo=None) == local_start:
            yield starts_at


def find_booking_slots(
    db: Session, day: date, duration_minutes: int, schedule: BookingScheduleSettings
) -> list[BookingSlot]:
    zone = ZoneInfo(schedule.timezone)
    now = datetime.now(UTC)
    if day < now.astimezone(zone).date():
        return []

    duration = timedelta(minutes=duration_minutes)
    candidates = []
    for starts_at in booking_slot_starts(day, schedule, zone):
        if starts_at <= now:
            continue
        try:
            ends_at = (starts_at + duration).astimezone(zone)
        except OverflowError:
            continue
        candidates.append((starts_at, ends_at))

    if not candidates:
        return []

    slots = (
        values(column("starts_at", UTCDateTime()), column("ends_at", UTCDateTime()))
        .data(candidates)
        .cte("candidate_slots")
    )
    statement = (
        select(slots.c.starts_at, slots.c.ends_at)
        .where(~has_booking_conflict(slots.c.starts_at, slots.c.ends_at))
        .order_by(slots.c.starts_at)
    )
    return [
        BookingSlot(starts_at=start.astimezone(zone), ends_at=end.astimezone(zone))
        for start, end in db.execute(statement)
    ]
