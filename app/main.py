from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError

from app.api.auth import router as auth_router
from app.api.booking_slots import router as booking_slots_router
from app.api.bookings import router as bookings_router
from app.api.health import router as health_router
from app.api.invoices import router as invoices_router
from app.api.manager_bookings import router as manager_bookings_router
from app.api.manager_invoices import router as manager_invoices_router
from app.api.manager_services import router as manager_services_router
from app.api.manager_workload import router as manager_workload_router
from app.api.mechanic_work_orders import router as mechanic_work_orders_router
from app.api.services import router as services_router
from app.api.users import router as users_router
from app.core.errors import validation_error_handler


def create_app() -> FastAPI:
    application = FastAPI(
        title="RPS auth-service",
        description="Пользователи, гараж, услуги, записи, работы механика и счета.",
        version="0.1.0",
    )
    application.add_exception_handler(RequestValidationError, validation_error_handler)
    application.include_router(health_router)
    application.include_router(auth_router)
    application.include_router(users_router)
    application.include_router(services_router)
    application.include_router(manager_services_router)
    application.include_router(bookings_router)
    application.include_router(booking_slots_router)
    application.include_router(manager_bookings_router)
    application.include_router(manager_workload_router)
    application.include_router(invoices_router)
    application.include_router(manager_invoices_router)
    application.include_router(mechanic_work_orders_router)
    return application


app = create_app()
