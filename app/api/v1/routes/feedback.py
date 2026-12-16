import datetime as dt
import logging

from fastapi import APIRouter, Depends, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import CalryException
from app.dependencies.auth import get_current_user
from app.dependencies.db import get_db
from app.models.app_feedback import AppFeedback
from app.models.user import User
from app.schemas.feedback import FeedbackCreate, FeedbackCreatedResponse

logger = logging.getLogger("app.api.feedback")
router = APIRouter()

# Abuse guard: a person writing in more than this in a day is almost certainly
# a loop or a script, not someone with ten separate ideas.
FEEDBACK_DAILY_LIMIT = 10
FEEDBACK_WINDOW = dt.timedelta(hours=24)


@router.post("", response_model=FeedbackCreatedResponse, status_code=status.HTTP_201_CREATED)
async def send_feedback(
    payload: FeedbackCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> FeedbackCreatedResponse:
    """Store a note from Settings → Send feedback."""
    since = dt.datetime.now(dt.UTC) - FEEDBACK_WINDOW
    recent = int(
        (
            await db.execute(
                select(func.count())
                .select_from(AppFeedback)
                .where(AppFeedback.user_id == current_user.id, AppFeedback.created_at >= since)
            )
        ).scalar_one()
    )
    if recent >= FEEDBACK_DAILY_LIMIT:
        raise CalryException("Too much feedback today. Try again tomorrow.", 429, "FEEDBACK_RATE_LIMITED")

    entry = AppFeedback(
        user_id=current_user.id,
        category=payload.category,
        message=payload.message,
        app_version=payload.app_version,
        platform=payload.platform,
        locale=payload.locale,
    )
    db.add(entry)
    await db.commit()
    logger.info("feedback_received user_id=%s category=%s", current_user.id, entry.category)
    return FeedbackCreatedResponse(id=entry.id)
