from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import User, UserRole
from app.schemas.booking import BookingParticipant


def list_mechanic_participants(db: Session) -> list[BookingParticipant]:
    statement = (
        select(User.id, User.name, User.email)
        .where(User.role == UserRole.MECHANIC)
        .order_by(User.email, User.id)
    )
    return [BookingParticipant.model_validate(mechanic) for mechanic in db.execute(statement)]
