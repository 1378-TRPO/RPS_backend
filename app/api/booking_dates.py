from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from fastapi import HTTPException, status


def booking_day_bounds(day: date, zone: ZoneInfo) -> tuple[datetime, datetime]:
    try:
        day_start = datetime.combine(day, time.min, zone).astimezone(UTC)
        day_end = datetime.combine(day + timedelta(days=1), time.min, zone).astimezone(UTC)
    except OverflowError as error:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=[
                {
                    "type": "value_error",
                    "loc": ["query", "date"],
                    "msg": "Date is outside the supported timezone range",
                }
            ],
        ) from error
    return day_start, day_end
