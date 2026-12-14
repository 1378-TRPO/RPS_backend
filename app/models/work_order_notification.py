from datetime import datetime
from uuid import UUID

from sqlalchemy import ForeignKey
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.booking import UTCDateTime


class WorkOrderCompletionNotification(Base):
    __tablename__ = "work_order_ready_notifications"

    work_order_id: Mapped[UUID] = mapped_column(ForeignKey("work_orders.id"), primary_key=True)
    processed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
