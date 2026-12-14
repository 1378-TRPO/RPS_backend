from bisect import bisect_left
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from app.core.config import BookingScheduleSettings
from app.models import Booking
from app.schemas.booking import BookingSlot
from app.schemas.workload import WorkloadFreeInterval
from app.services.booking_slots import booking_slot_starts


def working_boundary(local_time: datetime, zone: ZoneInfo) -> datetime:
    # A clock change can skip the configured opening or closing minute.
    while True:
        boundary = local_time.replace(tzinfo=zone).astimezone(UTC)
        if boundary.astimezone(zone).replace(tzinfo=None) == local_time:
            return boundary
        local_time += timedelta(minutes=1)


def workload_intervals(
    day: date, schedule: BookingScheduleSettings, zone: ZoneInfo, bookings: Sequence[Booking]
) -> tuple[BookingSlot | None, list[BookingSlot], list[WorkloadFreeInterval]]:
    """Split the working day using active bookings ordered by their start time."""
    opening = working_boundary(datetime.combine(day, schedule.opens_at), zone)
    closing = working_boundary(datetime.combine(day, schedule.closes_at), zone)
    if opening >= closing:
        return None, [], []

    # Work in UTC so duration and ordering stay correct across clock changes.
    busy = []
    for booking in bookings:
        start = max(opening, booking.starts_at)
        end = min(closing, booking.ends_at)
        if start >= end:
            continue
        if busy and start <= busy[-1][1]:
            previous_start, previous_end = busy[-1]
            busy[-1] = (previous_start, max(previous_end, end))
        else:
            busy.append((start, end))

    gaps = []
    cursor = opening
    for start, end in busy:
        if cursor < start:
            gaps.append((cursor, start))
        cursor = end
    if cursor < closing:
        gaps.append((cursor, closing))

    slot_starts = list(booking_slot_starts(day, schedule, zone))
    free_intervals = []
    for start, end in gaps:
        first_slot = bisect_left(slot_starts, start)
        end_slot = bisect_left(slot_starts, end)
        free_intervals.append(
            WorkloadFreeInterval(
                starts_at=start.astimezone(zone),
                ends_at=end.astimezone(zone),
                slot_starts=[slot.astimezone(zone) for slot in slot_starts[first_slot:end_slot]],
            )
        )

    working_hours = BookingSlot(
        starts_at=opening.astimezone(zone), ends_at=closing.astimezone(zone)
    )
    busy_intervals = [
        BookingSlot(starts_at=start.astimezone(zone), ends_at=end.astimezone(zone))
        for start, end in busy
    ]
    return working_hours, busy_intervals, free_intervals
