from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import and_, insert, literal, select, update
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from app.api.dependencies import require_roles
from app.db.session import get_db
from app.models import Booking, BookingStatus, Service, User, UserRole, Vehicle
from app.models.booking import BOOKING_SLOT_CONSTRAINT, UTCDateTime
from app.schemas.auth import ErrorResponse
from app.schemas.booking import BookingCreate, BookingResponse
from app.services.booking_slots import has_booking_conflict

router = APIRouter(
    prefix="/bookings",
    tags=["Bookings"],
    responses={
        401: {"model": ErrorResponse, "description": "Нет действительного Bearer-токена"},
        403: {"model": ErrorResponse, "description": "Доступно только клиенту"},
    },
)
CurrentClient = Annotated[User, Depends(require_roles(UserRole.CLIENT))]
DBSession = Annotated[Session, Depends(get_db)]


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    summary="Записаться на активную услугу",
    description=(
        "Передайте ID автомобиля из своего гаража, ID активной услуги и время начала "
        "со смещением UTC. Новая запись имеет статус pending. Сервер сохраняет название, "
        "цену и длительность услуги на момент записи. Время записи в ответе — UTC. "
        "Пересечения с pending и confirmed запрещены, смежные слоты разрешены."
    ),
    responses={
        404: {
            "model": ErrorResponse,
            "description": "Свой автомобиль или активная услуга не найдены",
        },
        409: {"model": ErrorResponse, "description": "Слот занят или устарел"},
    },
)
def create_booking(data: BookingCreate, user: CurrentClient, db: DBSession) -> BookingResponse:
    if data.starts_at <= datetime.now(UTC):
        raise HTTPException(status.HTTP_409_CONFLICT, "Booking start time has passed")

    owned_vehicle = (Vehicle.id == data.vehicle_id, Vehicle.client_id == user.id)
    active_service = (Service.id == data.service_id, Service.is_active.is_(True))
    vehicle = db.scalar(select(Vehicle).where(*owned_vehicle))
    if vehicle is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Vehicle not found")
    duration = db.scalar(select(Service.duration_minutes).where(*active_service))
    if duration is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Active service not found")

    try:
        ends_at = data.starts_at + timedelta(minutes=duration)
    except OverflowError as error:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=[
                {
                    "type": "value_error",
                    "loc": ["body", "starts_at"],
                    "msg": "Service end time is outside the supported UTC range",
                }
            ],
        ) from error

    # Read the snapshot in the insert itself, and require the inputs used for ends_at
    # and access checks to still be current. PostgreSQL locks those rows until commit.
    snapshot = (
        select(
            Vehicle.client_id,
            Vehicle.id,
            Service.id,
            Service.name,
            Service.price,
            Service.duration_minutes,
            literal(data.starts_at, type_=UTCDateTime()),
            literal(ends_at, type_=UTCDateTime()),
        )
        .join_from(Vehicle, Service, and_(*active_service))
        .where(
            *owned_vehicle,
            Service.duration_minutes == duration,
            ~has_booking_conflict(data.starts_at, ends_at),
        )
        .with_for_update(read=True, of=(Vehicle, Service))
    )
    columns = (
        "client_id",
        "vehicle_id",
        "service_id",
        "service_name",
        "service_price",
        "service_duration_minutes",
        "starts_at",
        "ends_at",
    )
    conflict = HTTPException(status.HTTP_409_CONFLICT, "Booking slot is no longer available")
    if db.get_bind().dialect.name == "postgresql":
        statement = (
            postgresql_insert(Booking)
            .from_select(columns, snapshot)
            .on_conflict_do_nothing(constraint=BOOKING_SLOT_CONSTRAINT)
        )
    else:
        statement = insert(Booking).from_select(columns, snapshot)

    try:
        booking = db.scalars(statement.returning(Booking)).one_or_none()
    except IntegrityError as error:
        db.rollback()
        if str(error.orig) == BOOKING_SLOT_CONSTRAINT:
            raise conflict from error
        raise
    if booking is None:
        raise conflict
    if booking.starts_at <= datetime.now(UTC):
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "Booking start time has passed")

    result = BookingResponse.from_booking(booking)
    db.commit()
    return result


@router.get(
    "/me",
    summary="Получить свои записи на обслуживание",
    description="Возвращает только записи текущего клиента по возрастанию времени начала.",
)
def list_bookings(user: CurrentClient, db: DBSession) -> list[BookingResponse]:
    statement = (
        select(Booking)
        .options(joinedload(Booking.vehicle))
        .where(Booking.client_id == user.id)
        .order_by(Booking.starts_at, Booking.id)
    )
    return [BookingResponse.from_booking(booking) for booking in db.scalars(statement)]


@router.post(
    "/{booking_id}/cancel",
    summary="Отменить свою запись на обслуживание",
    description=(
        "По UUID отменяет свою будущую запись со статусом pending или confirmed и освобождает "
        "слот. Запись и данные услуги на момент бронирования сохраняются в истории. Повторный "
        "вызов для cancelled возвращает ту же запись, в том числе после времени её начала."
    ),
    responses={
        404: {"model": ErrorResponse, "description": "Собственная запись с таким UUID не найдена"},
        409: {
            "model": ErrorResponse,
            "description": "Запись уже началась или недоступна для отмены",
        },
    },
)
def cancel_booking(booking_id: UUID, user: CurrentClient, db: DBSession) -> BookingResponse:
    owned_booking = (Booking.id == booking_id, Booking.client_id == user.id)
    statement = (
        update(Booking)
        .where(
            *owned_booking,
            Booking.status.in_((BookingStatus.PENDING, BookingStatus.CONFIRMED)),
            Booking.starts_at > datetime.now(UTC),
        )
        .values(status=BookingStatus.CANCELLED)
        .returning(Booking)
        .execution_options(populate_existing=True)
    )
    booking = db.scalars(statement).one_or_none()
    if booking is None:
        existing = db.scalar(
            select(Booking).where(*owned_booking).execution_options(populate_existing=True)
        )
        if existing is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Booking not found")
        if existing.status == BookingStatus.CANCELLED:
            return BookingResponse.from_booking(existing)
        if existing.starts_at <= datetime.now(UTC):
            raise HTTPException(status.HTTP_409_CONFLICT, "Booking start time has passed")
        raise HTTPException(status.HTTP_409_CONFLICT, "Booking cannot be cancelled in this status")

    # A concurrent transaction can hold the booking row past its start time.
    if booking.starts_at <= datetime.now(UTC):
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "Booking start time has passed")

    result = BookingResponse.from_booking(booking)
    db.commit()
    return result
