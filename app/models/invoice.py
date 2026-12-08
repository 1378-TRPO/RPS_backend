from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import Enum, ForeignKey, Index, Numeric, Text, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base
from app.models.booking import UTCDateTime
from app.models.work_order import WorkOrder


class InvoiceStatus(StrEnum):
    UNPAID = "unpaid"
    PAID = "paid"


class Invoice(Base):
    __tablename__ = "invoices"
    __table_args__ = (
        Index("ix_invoices_client_id_created_at_id", "client_id", "created_at", "id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    work_order_id: Mapped[UUID] = mapped_column(ForeignKey("work_orders.id"), unique=True)
    booking_id: Mapped[UUID] = mapped_column(ForeignKey("bookings.id"))
    client_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    service_name: Mapped[str] = mapped_column(Text)
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    status: Mapped[InvoiceStatus] = mapped_column(
        Enum(
            InvoiceStatus,
            name="invoice_status",
            native_enum=False,
            create_constraint=True,
            validate_strings=True,
            values_callable=lambda statuses: [status.value for status in statuses],
        ),
        default=InvoiceStatus.UNPAID,
        server_default=InvoiceStatus.UNPAID.value,
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=func.now())
    paid_at: Mapped[datetime | None] = mapped_column(UTCDateTime())

    work_order: Mapped[WorkOrder] = relationship(back_populates="invoice")
