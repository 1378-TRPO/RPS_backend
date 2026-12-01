from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.dependencies import require_roles
from app.core.config import BookingScheduleSettings, get_booking_schedule
from app.db.session import get_db
from app.models import Service, UserRole
from app.schemas.auth import ErrorResponse
from app.schemas.booking import BookingSlot, BookingSlotDate
from app.services.booking_slots import find_booking_slots

router = APIRouter(
    prefix="/booking-slots",
    tags=["Bookings"],
    dependencies=[Depends(require_roles(UserRole.CLIENT))],
    responses={
        401: {"model": ErrorResponse, "description": "Нет действительного Bearer-токена"},
        403: {"model": ErrorResponse, "description": "Доступно только клиенту"},
        404: {"model": ErrorResponse, "description": "Активная услуга не найдена"},
    },
)


@router.get(
    "",
    summary="Получить свободные слоты для услуги",
    description=(
        "Дата и время слотов указаны в часовом поясе СТО. Возвращаются только будущие "
        "старты в рабочих часах. Услуга может закончиться после закрытия. "
        "Свободный слот может быть занят до отправки POST /bookings."
    ),
)
def list_booking_slots(
    service_id: UUID,
    slot_date: Annotated[
        BookingSlotDate,
        Query(alias="date", description="Дата по местному времени СТО, YYYY-MM-DD."),
    ],
    db: Annotated[Session, Depends(get_db)],
    schedule: Annotated[BookingScheduleSettings, Depends(get_booking_schedule)],
) -> list[BookingSlot]:
    duration = db.scalar(
        select(Service.duration_minutes).where(
            Service.id == service_id, Service.is_active.is_(True)
        )
    )
    if duration is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Active service not found")

    try:
        return find_booking_slots(db, slot_date, duration, schedule)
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
