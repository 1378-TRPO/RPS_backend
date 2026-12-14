from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import Select, and_, select, update
from sqlalchemy.orm import Session, contains_eager, joinedload

from app.api.booking_dates import booking_day_bounds
from app.api.dependencies import require_roles
from app.core.config import BookingScheduleSettings, get_booking_schedule
from app.db.session import get_db
from app.models import (
    Booking,
    BookingStatus,
    User,
    UserRole,
    WorkOrder,
    WorkOrderCompletionNotification,
    WorkOrderStatus,
)
from app.schemas.auth import ErrorResponse
from app.schemas.work_order import WorkOrderFilters, WorkOrderResponse
from app.services.invoices import ensure_invoice
from app.services.notifications import (
    BookingNotifications,
    NotificationSender,
    get_notification_sender,
)

router = APIRouter(
    prefix="/mechanic/work-orders",
    tags=["Mechanic work orders"],
    responses={
        401: {"model": ErrorResponse, "description": "Нет действительного Bearer-токена"},
        403: {"model": ErrorResponse, "description": "Доступно только механику"},
    },
)
CurrentMechanic = Annotated[User, Depends(require_roles(UserRole.MECHANIC))]
DBSession = Annotated[Session, Depends(get_db)]
Schedule = Annotated[BookingScheduleSettings, Depends(get_booking_schedule)]
Sender = Annotated[NotificationSender, Depends(get_notification_sender)]
TRANSITION_ERRORS = {
    404: {"model": ErrorResponse, "description": "Заказ-наряд недоступен текущему механику"},
    409: {"model": ErrorResponse, "description": "Переход из текущего статуса недопустим"},
}


def work_order_query() -> Select[tuple[WorkOrder]]:
    return (
        select(WorkOrder)
        .join(WorkOrder.booking)
        .options(
            contains_eager(WorkOrder.booking).options(
                joinedload(Booking.client).load_only(User.id, User.name),
                joinedload(Booking.vehicle),
            )
        )
    )


def transition_work_order(
    db: Session,
    order_id: UUID,
    mechanic_id: UUID,
    expected: WorkOrderStatus,
    target: WorkOrderStatus,
) -> WorkOrder:
    eligible_booking = and_(
        Booking.mechanic_id == mechanic_id, Booking.status == BookingStatus.CONFIRMED
    )
    not_found = HTTPException(status.HTTP_404_NOT_FOUND, "Work order not found")
    if db.get_bind().dialect.name == "postgresql":
        # Serialize eligibility checks with reassignment and cancellation of the booking.
        booking_lock = (
            select(Booking.id)
            .join(Booking.work_order)
            .where(WorkOrder.id == order_id, eligible_booking)
            .with_for_update(of=Booking)
        )
        if db.scalar(booking_lock) is None:
            raise not_found

    # SQLite serializes writers and checks the booking eligibility in the UPDATE.
    now = datetime.now(UTC)
    changed = db.scalar(
        update(WorkOrder)
        .where(
            WorkOrder.id == order_id,
            WorkOrder.status == expected,
            WorkOrder.booking.has(eligible_booking),
        )
        .values(
            status=target,
            updated_at=now,
            completed_at=now if target == WorkOrderStatus.DONE else None,
        )
        .returning(WorkOrder.id)
    )
    order = db.scalar(
        work_order_query()
        .where(WorkOrder.id == order_id, eligible_booking)
        .execution_options(populate_existing=True)
    )
    if order is None:
        raise not_found
    if changed is None:
        raise HTTPException(status.HTTP_409_CONFLICT, f"Work order must be {expected.value}")
    return order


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
    mechanic: CurrentMechanic,
    db: DBSession,
    schedule: Schedule,
) -> list[WorkOrderResponse]:
    if queries.date == "":
        return []
    zone = ZoneInfo(schedule.timezone)
    day = queries.date if queries.date is not None else datetime.now(zone).date()
    day_start, day_end = booking_day_bounds(day, zone)
    statement = (
        work_order_query()
        .where(
            Booking.mechanic_id == mechanic.id,
            Booking.status == BookingStatus.CONFIRMED,
            Booking.starts_at >= day_start,
            Booking.starts_at < day_end,
        )
        .order_by(Booking.starts_at, WorkOrder.id)
    )
    return [WorkOrderResponse.from_work_order(order) for order in db.scalars(statement)]


@router.patch(
    "/{order_id}/start",
    summary="Начать работу по заказ-наряду",
    description="Назначенный механик переводит свой заказ из scheduled в in_progress.",
    responses=TRANSITION_ERRORS,
)
def start_work_order(order_id: UUID, mechanic: CurrentMechanic, db: DBSession) -> WorkOrderResponse:
    order = transition_work_order(
        db, order_id, mechanic.id, WorkOrderStatus.SCHEDULED, WorkOrderStatus.IN_PROGRESS
    )
    result = WorkOrderResponse.from_work_order(order)
    db.commit()
    return result


@router.patch(
    "/{order_id}/complete",
    summary="Завершить работу по заказ-наряду",
    description=(
        "Назначенный механик переводит свой заказ из in_progress в done. "
        "В той же транзакции создаётся один неоплаченный счёт по данным услуги на момент записи. "
        "После коммита формируется уведомление о готовности. В Sprint 5 работает заглушка "
        "отправителя. Повторное завершение возвращает 409."
    ),
    responses=TRANSITION_ERRORS,
)
def complete_work_order(
    order_id: UUID, mechanic: CurrentMechanic, db: DBSession, schedule: Schedule, sender: Sender
) -> WorkOrderResponse:
    try:
        order = transition_work_order(
            db, order_id, mechanic.id, WorkOrderStatus.IN_PROGRESS, WorkOrderStatus.DONE
        )
        ensure_invoice(db, order)
        db.add(WorkOrderCompletionNotification(work_order_id=order_id))
        result = WorkOrderResponse.from_work_order(order)
        db.commit()
    except Exception:
        db.rollback()
        raise
    BookingNotifications(db, sender, schedule.timezone).work_order_completed(order_id)
    return result
