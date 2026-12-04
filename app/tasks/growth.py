"""Growth experiments that call slow third parties outside the request path."""

import logging

from app.db.session import SessionLocal, engine
from app.models.user import User
from app.worker.async_runner import run_task
from app.worker.celery_app import celery_app

logger = logging.getLogger("app.tasks.growth")


def enqueue_reverse_trial(user_id: int, paywall_result: str | None) -> None:
    """Best-effort trigger from the request path. Never raises."""
    try:
        grant_reverse_trial_task.delay(user_id, paywall_result)
    except Exception as exc:  # broker unreachable etc.: the person simply stays free
        logger.warning("event=reverse_trial_enqueue_failed user_id=%s error=%s", user_id, exc)


@celery_app.task(name="app.tasks.growth.grant_reverse_trial")
def grant_reverse_trial_task(user_id: int, paywall_result: str | None) -> str:
    return run_task(_grant(user_id, paywall_result))


async def _grant(user_id: int, paywall_result: str | None) -> str:
    from app.services.reverse_trial import grant_reverse_trial

    try:
        async with SessionLocal() as db:
            user = await db.get(User, user_id)
            if user is None:
                return "missing_user"
            outcome = await grant_reverse_trial(db, user, paywall_result=paywall_result)
            logger.info("event=reverse_trial_outcome user_id=%s outcome=%s", user_id, outcome)
            return outcome
    finally:
        await engine.dispose()
