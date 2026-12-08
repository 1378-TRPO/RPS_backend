from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.models import Invoice, InvoiceStatus, WorkOrder, WorkOrderStatus


def ensure_invoice(db: Session, order: WorkOrder) -> Invoice:
    """Create the invoice in the caller's transaction or return the existing invoice."""
    if order.status != WorkOrderStatus.DONE:
        raise ValueError("An invoice requires a completed work order")

    booking = order.booking
    insert = postgresql_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    statement = (
        insert(Invoice)
        .values(
            work_order_id=order.id,
            booking_id=booking.id,
            client_id=booking.client_id,
            service_name=booking.service_name,
            amount=booking.service_price,
            created_at=datetime.now(UTC),
        )
        .on_conflict_do_nothing(index_elements=[Invoice.work_order_id])
        .returning(Invoice)
    )
    invoice = db.scalar(statement)
    if invoice is not None:
        return invoice
    return db.scalars(select(Invoice).where(Invoice.work_order_id == order.id)).one()


def mark_invoice_paid(db: Session, invoice_id: UUID) -> Invoice | None:
    statement = (
        update(Invoice)
        .where(Invoice.id == invoice_id, Invoice.status == InvoiceStatus.UNPAID)
        .values(status=InvoiceStatus.PAID, paid_at=datetime.now(UTC))
        .returning(Invoice)
        .execution_options(populate_existing=True)
    )
    invoice = db.scalar(statement)
    if invoice is not None:
        return invoice
    return db.get(Invoice, invoice_id, populate_existing=True)
