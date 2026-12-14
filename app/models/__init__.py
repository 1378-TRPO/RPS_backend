"""Import models so SQLAlchemy and Alembic discover all tables."""

from app.models.booking import Booking, BookingStatus
from app.models.booking_notification import BookingConfirmationNotification
from app.models.invoice import Invoice, InvoiceStatus
from app.models.service import Service
from app.models.user import User, UserRole
from app.models.vehicle import Vehicle
from app.models.work_order import WorkOrder, WorkOrderStatus
from app.models.work_order_notification import WorkOrderCompletionNotification

__all__ = [
    "Booking",
    "BookingConfirmationNotification",
    "BookingStatus",
    "Invoice",
    "InvoiceStatus",
    "Service",
    "User",
    "UserRole",
    "Vehicle",
    "WorkOrder",
    "WorkOrderCompletionNotification",
    "WorkOrderStatus",
]
