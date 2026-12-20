from typing import Literal

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ForbiddenException
from app.dependencies.auth import get_current_user
from app.models.user import User
from app.models.user_consent import UserConsent

ConsentKind = Literal["health_data", "ai_processing"]
_USER_FIELD = {"health_data": "health_data_consent", "ai_processing": "ai_data_consent"}


async def record_consent(
    db: AsyncSession, user: User, *, kind: ConsentKind, granted: bool, version: str, locale: str | None = None
) -> None:
    """Store the decision as evidence and mirror it on the account."""
    db.add(UserConsent(user_id=user.id, kind=kind, granted=granted, version=version, locale=locale))
    setattr(user, _USER_FIELD[kind], granted)
    await db.flush()


def ai_processing_withdrawn(user: User) -> bool:
    """True once the user switched AI data sharing off.

    Null is not a withdrawal: builds that predate server-side consent ask for
    it on the device before every AI feature but never report the answer.
    """
    return user.ai_data_consent is False


async def require_ai_consent(current_user: User = Depends(get_current_user)) -> None:
    """Route dependency: no personal data goes to AI providers after a withdrawal."""
    if ai_processing_withdrawn(current_user):
        raise ForbiddenException("AI data sharing is off. Turn it on in Settings.", "AI_CONSENT_REQUIRED")
