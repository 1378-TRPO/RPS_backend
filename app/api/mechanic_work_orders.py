from datetime import datetime
from typing import Annotated
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.orm import Session, contains_eager, joinedload

from app.api.booking_dates import booking_day_bounds
from app.api.dependencies import require_roles
from app.core.config import BookingScheduleSettings, get_booking_schedule
from app.db.session import get_db
from app.models import Booking, BookingStatus, User, UserRole, WorkOrder
from app.schemas.auth import ErrorResponse
from app.schemas.work_order import WorkOrderFilters, WorkOrderResponse

router = APIRouter(
    prefix="/mechanic/work-orders",
    tags=["Mechanic work orders"],
    responses={
        401: {"model": ErrorResponse, "description": "Нет действительного Bearer-токена"},
        403: {"model": ErrorResponse, "description": "Доступно только механику"},
    },
)


@router.get(
    "",
    summary="Получить дневной список работ механика",
    description=(
        "Возвращает только подтверждённые записи текущего механика из Bearer-токена. "
        "Список отсортирован по началу записи, затем по ID заказ-наряда. "
        "Время в ответе — UTC. Клиент представлен только ID и именем."
    ),
)
def list_work_orders(
    queries: Annotated[WorkOrderFilters, Query()],
    mechanic: Annotated[User, Depends(require_roles(UserRole.MECHANIC))],
    db: Annotated[Session, Depends(get_db)],
    schedule: Annotated[BookingScheduleSettings, Depends(get_booking_schedule)],
) -> list[WorkOrderResponse]:
    if queries.date == "":
        return []
    zone = ZoneInfo(schedule.timezone)
    day = queries.date if queries.date is not None else datetime.now(zone).date()
    day_start, day_end = booking_day_bounds(day, zone)
    statement = (
        select(WorkOrder)
        .join(WorkOrder.booking)
        .options(
            contains_eager(WorkOrder.booking).options(
                joinedload(Booking.client).load_only(User.id, User.name),
                joinedload(Booking.vehicle),
            )
        )
        .where(
            Booking.mechanic_id == mechanic.id,
            Booking.status == BookingStatus.CONFIRMED,
            Booking.starts_at >= day_start,
            Booking.starts_at < day_end,
        )
        .order_by(Booking.starts_at, WorkOrder.id)
    )
    return [WorkOrderResponse.from_work_order(order) for order in db.scalars(statement)]
