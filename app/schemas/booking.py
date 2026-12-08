import re
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Annotated, Self
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    field_serializer,
    field_validator,
)

from app.models import Booking, BookingStatus
from app.schemas.invoice import InvoiceResponse
from app.schemas.vehicle import VehicleResponse, VehicleSummary


def require_calendar_date(value: object) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value) is None:
        raise ValueError("Use a calendar date in YYYY-MM-DD format")
    return value


BookingDate = Annotated[date, BeforeValidator(require_calendar_date)]


class BookingSlot(BaseModel):
    starts_at: AwareDatetime
    ends_at: AwareDatetime


class BookingCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    service_id: UUID
    vehicle_id: UUID
    starts_at: AwareDatetime = Field(
        description="Будущее время начала в ISO 8601 с Z или смещением UTC.",
        examples=["2030-07-12T10:00:00+03:00"],
    )

    @field_validator("starts_at", mode="before")
    @classmethod
    def require_iso_datetime_string(cls, value: object) -> str:
        if not isinstance(value, str) or "T" not in value.upper():
            raise ValueError("An ISO 8601 datetime string with a timezone is required")
        return value

    @field_validator("starts_at")
    @classmethod
    def normalize_start(cls, value: datetime) -> datetime:
        try:
            return value.astimezone(UTC)
        except OverflowError as error:
            raise ValueError("Start time is outside the supported UTC range") from error


class BookingServiceSnapshot(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID = Field(validation_alias="service_id")
    name: str = Field(validation_alias="service_name")
    price: Decimal = Field(
        validation_alias="service_price",
        description="Цена при записи. Десятичная строка с двумя знаками после точки.",
        examples=["1250.50"],
    )
    duration_minutes: int = Field(validation_alias="service_duration_minutes")

    @field_serializer("price", when_used="json")
    def serialize_price(self, price: Decimal) -> str:
        return format(price, ".2f")


class BookingResponse(BaseModel):
    id: UUID
    client_id: UUID
    vehicle: VehicleResponse
    service: BookingServiceSnapshot = Field(description="Данные услуги на момент записи.")
    starts_at: AwareDatetime
    ends_at: AwareDatetime
    status: BookingStatus
    mechanic_id: UUID | None
    created_at: AwareDatetime
    updated_at: AwareDatetime

    @classmethod
    def from_booking(cls, booking: Booking) -> Self:
        return cls(
            id=booking.id,
            client_id=booking.client_id,
            vehicle=VehicleResponse.model_validate(booking.vehicle),
            service=BookingServiceSnapshot.model_validate(booking),
            starts_at=booking.starts_at,
            ends_at=booking.ends_at,
            status=booking.status,
            mechanic_id=booking.mechanic_id,
            created_at=booking.created_at,
            updated_at=booking.updated_at,
        )


class BookingParticipant(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str | None
    email: str


class MechanicAssignment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mechanic_id: UUID


class ManagerCommentUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    manager_comment: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]
        | None
    ) = Field(description="Комментарий для механика. Передайте null, чтобы очистить.")

    @field_validator("manager_comment")
    @classmethod
    def reject_null_character(cls, value: str | None) -> str | None:
        if value is not None and "\x00" in value:
            raise ValueError("NUL characters are not allowed")
        return value


class ManagerBookingResponse(BaseModel):
    id: UUID
    client: BookingParticipant
    vehicle: VehicleSummary
    service: BookingServiceSnapshot
    starts_at: AwareDatetime
    ends_at: AwareDatetime
    status: BookingStatus
    mechanic: BookingParticipant | None
    manager_comment: str | None
    invoice: InvoiceResponse | None = Field(description="Счёт за завершённую работу.")

    @classmethod
    def from_booking(cls, booking: Booking) -> Self:
        mechanic = booking.mechanic
        invoice = booking.work_order.invoice if booking.work_order is not None else None
        return cls(
            id=booking.id,
            client=BookingParticipant.model_validate(booking.client),
            vehicle=VehicleSummary.model_validate(booking.vehicle),
            service=BookingServiceSnapshot.model_validate(booking),
            starts_at=booking.starts_at,
            ends_at=booking.ends_at,
            status=booking.status,
            mechanic=BookingParticipant.model_validate(mechanic) if mechanic is not None else None,
            manager_comment=booking.manager_comment,
            invoice=InvoiceResponse.model_validate(invoice) if invoice is not None else None,
        )
