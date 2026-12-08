from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.api.dependencies import require_roles
from app.db.session import get_db
from app.models import UserRole
from app.schemas.auth import ErrorResponse
from app.schemas.invoice import InvoiceResponse, MarkInvoicePaidRequest
from app.services.invoices import mark_invoice_paid

router = APIRouter(
    prefix="/manager/invoices",
    tags=["Manager invoices"],
    dependencies=[Depends(require_roles(UserRole.MANAGER))],
    responses={
        401: {"model": ErrorResponse, "description": "Нет действительного Bearer-токена"},
        403: {"model": ErrorResponse, "description": "Доступно только менеджеру"},
    },
)
DBSession = Annotated[Session, Depends(get_db)]


@router.patch(
    "/{invoice_id}/mark-paid",
    summary="Отметить счёт оплаченным",
    description=(
        "Переводит счёт из unpaid в paid и фиксирует время оплаты в UTC. "
        "Повторный запрос возвращает счёт с датой первой отметки. "
        "Вызовите ручку без тела запроса."
    ),
    responses={404: {"model": ErrorResponse, "description": "Счёт не найден"}},
)
def mark_paid(
    invoice_id: UUID, db: DBSession, _payload: MarkInvoicePaidRequest | None = None
) -> InvoiceResponse:
    invoice = mark_invoice_paid(db, invoice_id)
    if invoice is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Invoice not found")
    response = InvoiceResponse.model_validate(invoice)
    db.commit()
    return response
