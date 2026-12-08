from app.models import Booking, BookingStatus, WorkOrder


def ensure_work_order(booking: Booking) -> None:
    # The preceding booking UPDATE serializes confirmation and assignment for this row.
    if (
        booking.status == BookingStatus.CONFIRMED
        and booking.mechanic_id is not None
        and booking.work_order is None
    ):
        booking.work_order = WorkOrder()
