from typing import Annotated
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from app.api.booking_dates import booking_day_bounds
from app.api.dependencies import require_roles
from app.core.config import BookingScheduleSettings, get_booking_schedule
from app.db.session import get_db
from app.models import Booking, User, UserRole
from app.schemas.auth import ErrorResponse
from app.schemas.booking import BookingDate
from app.schemas.workload import ManagerWorkloadResponse, WorkloadBooking
from app.services.booking_slots import ACTIVE_BOOKING_STATUSES
from app.services.mechanics import list_mechanic_participants
from app.services.workload import workload_intervals

router = APIRouter(
    prefix="/manager/workload",
    tags=["Manager bookings"],
    dependencies=[Depends(require_roles(UserRole.MANAGER))],
    responses={
        401: {"model": ErrorResponse, "description": "Нет действительного Bearer-токена"},
        403: {"model": ErrorResponse, "description": "Доступно только менеджеру"},
    },
)


@router.get(
    "",
    summary="Получить дневную загрузку СТО",
    description=(
        "Возвращает всех механиков, активные записи выбранного дня и глобальные интервалы "
        "загрузки в часовом поясе СТО. Записи без механика тоже занимают общее время."
    ),
)
def get_manager_workload(
    day: Annotated[BookingDate, Query(alias="date", description="Дата в часовом поясе СТО.")],
    db: Annotated[Session, Depends(get_db)],
    schedule: Annotated[BookingScheduleSettings, Depends(get_booking_schedule)],
) -> ManagerWorkloadResponse:
    zone = ZoneInfo(schedule.timezone)
    day_start, day_end = booking_day_bounds(day, zone)
    statement = (
        select(Booking)
        .options(
            joinedload(Booking.client).load_only(User.id, User.name, User.email),
            joinedload(Booking.vehicle),
        )
        .where(
            Booking.status.in_(ACTIVE_BOOKING_STATUSES),
            Booking.starts_at < day_end,
            Booking.ends_at > day_start,
        )
        .order_by(Booking.starts_at, Booking.id)
    )
    bookings = db.scalars(statement).all()
    working_hours, busy_intervals, free_intervals = workload_intervals(
        day, schedule, zone, bookings
    )
    return ManagerWorkloadResponse(
        date=day,
        timezone=schedule.timezone,
        slot_step_minutes=schedule.slot_step_minutes,
        working_hours=working_hours,
        mechanics=list_mechanic_participants(db),
        bookings=[
            WorkloadBooking.from_booking(booking, zone)
            for booking in bookings
            if booking.starts_at >= day_start
        ],
        busy_intervals=busy_intervals,
        free_intervals=free_intervals,
    )
