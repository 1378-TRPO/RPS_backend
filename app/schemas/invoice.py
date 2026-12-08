from decimal import Decimal
from typing import Annotated
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, WithJsonSchema, field_serializer

from app.models import InvoiceStatus


class MarkInvoicePaidRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class InvoiceHistoryQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")


class InvoiceDetails(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    work_order_id: UUID
    booking_id: UUID
    service_name: str
    amount: Decimal
    status: InvoiceStatus
    created_at: AwareDatetime
    paid_at: AwareDatetime | None = Field(description="Время первой отметки об оплате в UTC.")


class InvoiceResponse(InvoiceDetails):
    client_id: UUID
    amount: Decimal = Field(
        description="Стоимость услуги на момент записи. Строка с двумя знаками после точки.",
        examples=["1250.50"],
    )

    @field_serializer("amount", when_used="json")
    def serialize_amount(self, amount: Decimal) -> str:
        return format(amount, ".2f")


class ClientInvoiceResponse(InvoiceDetails):
    amount: Annotated[Decimal, WithJsonSchema({"type": "number"}, mode="serialization")] = Field(
        description="Стоимость услуги на момент записи. Число с двумя знаками после точки.",
        examples=[1250.5],
    )
