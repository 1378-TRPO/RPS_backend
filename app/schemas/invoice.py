from decimal import Decimal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_serializer

from app.models import InvoiceStatus


class MarkInvoicePaidRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class InvoiceResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    work_order_id: UUID
    booking_id: UUID
    client_id: UUID
    service_name: str
    amount: Decimal = Field(
        description="Стоимость услуги на момент записи. Строка с двумя знаками после точки.",
        examples=["1250.50"],
    )
    status: InvoiceStatus
    created_at: AwareDatetime
    paid_at: AwareDatetime | None = Field(description="Время первой отметки об оплате в UTC.")

    @field_serializer("amount", when_used="json")
    def serialize_amount(self, amount: Decimal) -> str:
        return format(amount, ".2f")
