from datetime import date
from typing import Literal, Self
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, BaseModel, Field

from app.models import Booking, BookingStatus
from app.schemas.booking import BookingParticipant, BookingServiceSnapshot, BookingSlot
from app.schemas.vehicle import VehicleSummary


class WorkloadBooking(BookingSlot):
    id: UUID
    status: Literal[BookingStatus.PENDING, BookingStatus.CONFIRMED]
    mechanic_id: UUID | None = Field(description="UUID механика или null до назначения.")
    client: BookingParticipant
    vehicle: VehicleSummary
    service: BookingServiceSnapshot

    @classmethod
    def from_booking(cls, booking: Booking, zone: ZoneInfo) -> Self:
        return cls(
            id=booking.id,
            status=booking.status,
            mechanic_id=booking.mechanic_id,
            starts_at=booking.starts_at.astimezone(zone),
            ends_at=booking.ends_at.astimezone(zone),
            client=BookingParticipant.model_validate(booking.client),
            vehicle=VehicleSummary.model_validate(booking.vehicle),
            service=BookingServiceSnapshot.model_validate(booking),
        )


class WorkloadFreeInterval(BookingSlot):
    slot_starts: list[AwareDatetime] = Field(
        description="Точки сетки BOOKING_SLOT_STEP_MINUTES внутри свободного интервала."
    )


class ManagerWorkloadResponse(BaseModel):
    date: date
    timezone: str
    slot_step_minutes: int
    working_hours: BookingSlot | None
    mechanics: list[BookingParticipant]
    bookings: list[WorkloadBooking] = Field(
        description="Записи pending и confirmed, которые начинаются в выбранный день."
    )
    busy_intervals: list[BookingSlot] = Field(
        description="Глобально занятое время внутри рабочих часов, включая переходящие записи."
    )
    free_intervals: list[WorkloadFreeInterval] = Field(
        description="Свободные промежутки внутри рабочих часов для всего СТО."
    )
