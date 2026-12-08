from typing import Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from app.models import WorkOrder, WorkOrderStatus
from app.schemas.booking import BookingDate, BookingServiceSnapshot
from app.schemas.vehicle import VehicleSummary


class WorkOrderFilters(BaseModel):
    model_config = ConfigDict(extra="forbid")

    date: BookingDate | Literal[""] | None = Field(
        default=None,
        description="Дата начала в часовом поясе СТО. Без параметра — сегодня. Пустая строка — [].",
    )


class WorkOrderClient(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str | None


class WorkOrderResponse(BaseModel):
    id: UUID
    booking_id: UUID
    mechanic_id: UUID
    client: WorkOrderClient
    vehicle: VehicleSummary
    service: BookingServiceSnapshot = Field(description="Услуга и её данные на момент записи.")
    starts_at: AwareDatetime
    ends_at: AwareDatetime
    status: WorkOrderStatus
    completed_at: AwareDatetime | None = Field(description="Момент завершения работы в UTC.")
    manager_comment: str | None
    created_at: AwareDatetime
    updated_at: AwareDatetime

    @classmethod
    def from_work_order(cls, order: WorkOrder) -> Self:
        booking = order.booking
        return cls(
            id=order.id,
            booking_id=order.booking_id,
            mechanic_id=booking.mechanic_id,
            client=WorkOrderClient.model_validate(booking.client),
            vehicle=VehicleSummary.model_validate(booking.vehicle),
            service=BookingServiceSnapshot.model_validate(booking),
            starts_at=booking.starts_at,
            ends_at=booking.ends_at,
            status=order.status,
            completed_at=order.completed_at,
            manager_comment=booking.manager_comment,
            created_at=order.created_at,
            updated_at=order.updated_at,
        )
