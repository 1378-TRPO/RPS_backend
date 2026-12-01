from datetime import UTC, datetime, time, timedelta
from typing import Annotated
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import Select, select, update
from sqlalchemy.orm import Session, joinedload

from app.api.dependencies import require_roles
from app.core.config import BookingScheduleSettings, get_booking_schedule
from app.db.session import get_db
from app.models import Booking, BookingStatus, User, UserRole
from app.schemas.auth import ErrorResponse
from app.schemas.booking import (
    BookingDate,
    BookingParticipant,
    ManagerBookingResponse,
    MechanicAssignment,
)
from app.services.booking_slots import has_booking_conflict

router = APIRouter(
    prefix="/manager/bookings",
    tags=["Manager bookings"],
    dependencies=[Depends(require_roles(UserRole.MANAGER))],
    responses={
        401: {"model": ErrorResponse, "description": "Нет действительного Bearer-токена"},
        403: {"model": ErrorResponse, "description": "Доступно только менеджеру"},
    },
)
DBSession = Annotated[Session, Depends(get_db)]
Schedule = Annotated[BookingScheduleSettings, Depends(get_booking_schedule)]
ASSIGNABLE_STATUSES = (BookingStatus.PENDING, BookingStatus.CONFIRMED)


def manager_booking_query() -> Select[tuple[Booking]]:
    return select(Booking).options(
        joinedload(Booking.client).load_only(User.id, User.name, User.email),
        joinedload(Booking.vehicle),
        joinedload(Booking.mechanic).load_only(User.id, User.name, User.email),
    )


def get_manager_booking(booking_id: UUID, db: Session) -> Booking:
    statement = manager_booking_query().where(Booking.id == booking_id)
    booking = db.scalar(statement.execution_options(populate_existing=True))
    if booking is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Booking not found")
    return booking


@router.get(
    "",
    summary="Получить список записей на обслуживание",
    description="Фильтры по дате начала в часовом поясе СТО и по статусу можно сочетать.",
)
def list_bookings(
    db: DBSession,
    schedule: Schedule,
    start_date: Annotated[
        BookingDate | None, Query(alias="date", description="Дата начала в часовом поясе СТО.")
    ] = None,
    booking_status: Annotated[BookingStatus | None, Query(alias="status")] = None,
) -> list[ManagerBookingResponse]:
    statement = manager_booking_query()
    if start_date is not None:
        zone = ZoneInfo(schedule.timezone)
        try:
            day_start = datetime.combine(start_date, time.min, zone).astimezone(UTC)
            day_end = datetime.combine(start_date + timedelta(days=1), time.min, zone).astimezone(
                UTC
            )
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
        statement = statement.where(Booking.starts_at >= day_start, Booking.starts_at < day_end)
    if booking_status is not None:
        statement = statement.where(Booking.status == booking_status)
    statement = statement.order_by(Booking.starts_at, Booking.id)
    return [ManagerBookingResponse.from_booking(booking) for booking in db.scalars(statement)]


@router.get("/mechanics", summary="Получить список механиков для назначения")
def list_mechanics(db: DBSession) -> list[BookingParticipant]:
    statement = (
        select(User.id, User.name, User.email)
        .where(User.role == UserRole.MECHANIC)
        .order_by(User.email, User.id)
    )
    return [BookingParticipant.model_validate(mechanic) for mechanic in db.execute(statement)]


@router.patch(
    "/{booking_id}/confirm",
    summary="Подтвердить ожидающую запись",
    description="Переводит pending в confirmed. Для остальных статусов возвращает 409.",
    responses={
        404: {"model": ErrorResponse, "description": "Запись не найдена"},
        409: {"model": ErrorResponse, "description": "Подтвердить можно только pending"},
    },
)
def confirm_booking(booking_id: UUID, db: DBSession) -> ManagerBookingResponse:
    statement = (
        update(Booking)
        .where(Booking.id == booking_id, Booking.status == BookingStatus.PENDING)
        .values(status=BookingStatus.CONFIRMED)
        .returning(Booking.id)
    )
    changed = db.scalar(statement)
    booking = get_manager_booking(booking_id, db)
    if changed is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Only pending bookings can be confirmed")

    result = ManagerBookingResponse.from_booking(booking)
    db.commit()
    return result


@router.patch(
    "/{booking_id}/mechanic",
    summary="Назначить или переназначить механика",
    description=(
        "Назначает пользователя с ролью mechanic на запись pending или confirmed. "
        "Статус записи сохраняется. Повторное назначение того же механика возвращает 200. "
        "Если у механика есть пересекающаяся активная запись, возвращает 409."
    ),
    responses={
        404: {"model": ErrorResponse, "description": "Запись или механик не найдены"},
        409: {"model": ErrorResponse, "description": "Механик занят или запись недоступна"},
    },
)
def assign_mechanic(
    booking_id: UUID, data: MechanicAssignment, db: DBSession
) -> ManagerBookingResponse:
    candidate = select(User.id).where(User.id == data.mechanic_id, User.role == UserRole.MECHANIC)
    # PostgreSQL serializes assignments to this mechanic before the next statement's
    # snapshot. SQLite serializes writers and checks the predicates in the UPDATE.
    if db.scalar(candidate.with_for_update()) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Mechanic not found")

    statement = (
        update(Booking)
        .where(
            Booking.id == booking_id,
            Booking.status.in_(ASSIGNABLE_STATUSES),
            Booking.mechanic_id.is_distinct_from(data.mechanic_id),
            candidate.exists(),
            ~has_booking_conflict(
                Booking.starts_at,
                Booking.ends_at,
                mechanic_id=data.mechanic_id,
                exclude_booking_id=booking_id,
            ),
        )
        .values(mechanic_id=data.mechanic_id)
        .returning(Booking.id)
    )
    changed = db.scalar(statement)
    booking = get_manager_booking(booking_id, db)
    if changed is None:
        if booking.status not in ASSIGNABLE_STATUSES:
            raise HTTPException(
                status.HTTP_409_CONFLICT, "Only pending or confirmed bookings can be assigned"
            )
        if db.scalar(candidate) is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Mechanic not found")
        if booking.mechanic_id == data.mechanic_id:
            return ManagerBookingResponse.from_booking(booking)
        raise HTTPException(status.HTTP_409_CONFLICT, "Mechanic already has an overlapping booking")

    result = ManagerBookingResponse.from_booking(booking)
    db.commit()
    return result
