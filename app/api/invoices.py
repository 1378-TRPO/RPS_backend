from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response
from simplejson import dumps
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.dependencies import require_roles
from app.db.session import get_db
from app.models import Invoice, User, UserRole
from app.schemas.auth import ErrorResponse
from app.schemas.invoice import ClientInvoiceResponse, InvoiceHistoryQuery

router = APIRouter(
    prefix="/invoices",
    tags=["Invoices"],
    responses={
        401: {"model": ErrorResponse, "description": "Нет действительного Bearer-токена"},
        403: {"model": ErrorResponse, "description": "Доступно только клиенту"},
    },
)
AMOUNT_SCALE = Decimal("0.01")


@router.get(
    "/me",
    summary="Получить историю своих счетов",
    description=(
        "Возвращает счета текущего клиента из Bearer-токена, от новых к старым. "
        "Сумма представлена числом с двумя знаками после точки, даты — в UTC."
    ),
    response_model=list[ClientInvoiceResponse],
    responses={422: {"description": "Параметры запроса не поддерживаются"}},
)
def list_my_invoices(
    client: Annotated[User, Depends(require_roles(UserRole.CLIENT))],
    db: Annotated[Session, Depends(get_db)],
    _query: Annotated[InvoiceHistoryQuery, Query()],
) -> Response:
    statement = (
        select(Invoice)
        .where(Invoice.client_id == client.id)
        .order_by(Invoice.created_at.desc(), Invoice.id.desc())
    )
    history = []
    for invoice in db.scalars(statement):
        item = ClientInvoiceResponse.model_validate(invoice)
        # Preserve Decimal until the response is encoded as JSON.
        fields = item.model_dump(mode="json", exclude={"amount"})
        fields["amount"] = item.amount.quantize(AMOUNT_SCALE)
        history.append(fields)

    return Response(
        content=dumps(history, use_decimal=True, ensure_ascii=False, separators=(",", ":")),
        media_type="application/json",
    )
