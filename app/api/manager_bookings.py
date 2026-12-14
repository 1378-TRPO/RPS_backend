from typing import Annotated
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import Select, select, update
from sqlalchemy.orm import Session, joinedload

from app.api.booking_dates import booking_day_bounds
from app.api.dependencies import require_roles
from app.core.config import BookingScheduleSettings, get_booking_schedule
from app.db.session import get_db
from app.models import (
    Booking,
    BookingConfirmationNotification,
    BookingStatus,
    User,
    UserRole,
    WorkOrder,
)
from app.schemas.auth import ErrorResponse
from app.schemas.booking import (
    BookingDate,
    BookingParticipant,
    ManagerBookingResponse,
    ManagerCommentUpdate,
    MechanicAssignment,
)
from app.services.booking_slots import has_booking_conflict
from app.services.notifications import (
    BookingNotifications,
    NotificationSender,
    get_notification_sender,
)
from app.services.work_orders import ensure_work_order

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
Sender = Annotated[NotificationSender, Depends(get_notification_sender)]
ASSIGNABLE_STATUSES = (BookingStatus.PENDING, BookingStatus.CONFIRMED)


def manager_booking_query() -> Select[tuple[Booking]]:
    return select(Booking).options(
        joinedload(Booking.client).load_only(User.id, User.name, User.email),
        joinedload(Booking.vehicle),
        joinedload(Booking.mechanic).load_only(User.id, User.name, User.email),
        joinedload(Booking.work_order).joinedload(WorkOrder.invoice),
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
    description=(
        "Фильтры по дате начала в часовом поясе СТО и по статусу можно сочетать. "
        "В завершённой работе возвращается счёт с суммой и статусом оплаты."
    ),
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
        day_start, day_end = booking_day_bounds(start_date, ZoneInfo(schedule.timezone))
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
    description=(
        "Переводит pending в confirmed. Если механик уже назначен, создаёт заказ-наряд. "
        "После фиксации статуса обрабатывает подтверждение через интерфейс уведомлений. "
        "В Sprint 5 работает заглушка отправителя. Для остальных статусов возвращает 409."
    ),
    responses={
        404: {"model": ErrorResponse, "description": "Запись не найдена"},
        409: {"model": ErrorResponse, "description": "Подтвердить можно только pending"},
    },
)
def confirm_booking(
    booking_id: UUID, db: DBSession, schedule: Schedule, sender: Sender
) -> ManagerBookingResponse:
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

    ensure_work_order(booking)
    db.add(BookingConfirmationNotification(booking_id=booking_id))
    result = ManagerBookingResponse.from_booking(booking)
    db.commit()
    BookingNotifications(db, sender, schedule.timezone).booking_confirmed(booking_id)
    return result


@router.patch(
    "/{booking_id}/mechanic",
    summary="Назначить или переназначить механика",
    description=(
        "Назначает пользователя с ролью mechanic на запись pending или confirmed. "
        "Статус записи сохраняется. Повторное назначение того же механика возвращает 200. "
        "Для подтверждённой записи создаёт заказ-наряд или сохраняет существующий при замене. "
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

    ensure_work_order(booking)
    result = ManagerBookingResponse.from_booking(booking)
    db.commit()
    return result


@router.patch(
    "/{booking_id}/comment",
    summary="Сохранить или очистить комментарий для механика",
    description=(
        "Сохраняет комментарий для записи pending или confirmed. "
        "Механик видит его в списке заказов после подтверждения и назначения. "
        "Чтобы очистить комментарий, передайте manager_comment: null."
    ),
    responses={
        404: {"model": ErrorResponse, "description": "Запись не найдена"},
        409: {"model": ErrorResponse, "description": "Запись отменена"},
    },
)
def update_booking_comment(
    booking_id: UUID, data: ManagerCommentUpdate, db: DBSession
) -> ManagerBookingResponse:
    statement = (
        update(Booking)
        .where(Booking.id == booking_id, Booking.status.in_(ASSIGNABLE_STATUSES))
        .values(manager_comment=data.manager_comment)
        .returning(Booking.id)
    )
    changed = db.scalar(statement)
    booking = get_manager_booking(booking_id, db)
    if changed is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Only active bookings can be commented on")

    result = ManagerBookingResponse.from_booking(booking)
    db.commit()
    return result
