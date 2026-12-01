import datetime as dt
import math

from fastapi import Depends, Header, Request, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.client_time import TIMEZONE_HEADER, UTC_ZONE, parse_timezone, set_timezone
from app.core.exceptions import AuthException, CalryException
from app.core.observability import set_sentry_user
from app.core.security import verify_firebase_token
from app.dependencies.db import get_db
from app.models.admin import UserDeletionJob
from app.models.user import User
from app.repositories.user import UserRepository

# Initialize standard Bearer HTTP verification scheme
security = HTTPBearer(auto_error=True)

_SUPPORTED_LOCALES = frozenset({"en", "it", "es", "zh", "ja", "ar", "de", "fr"})


def _reported_locale(accept_language: str | None) -> str | None:
    """Resolve the first supported language from an Accept-Language header.

    Returns None when the header is absent, empty, or contains no valid
    language tag so missing headers never overwrite a stored user locale.
    """
    if not accept_language or not accept_language.strip():
        return None

    candidates: list[tuple[float, int, str]] = []
    for idx, raw_part in enumerate(accept_language.split(",")):
        segments = raw_part.split(";")
        tag = segments[0].strip()
        if not tag:
            continue
        q = 1.0
        invalid_q = False
        for param in segments[1:]:
            param = param.strip()
            if param.lower().startswith("q="):
                try:
                    q = float(param[2:].strip())
                except ValueError:
                    invalid_q = True
                    break
        if invalid_q or math.isnan(q) or q <= 0:
            continue
        candidates.append((q, idx, tag))

    candidates.sort(key=lambda item: (-item[0], item[1]))
    saw_valid_tag = False
    for _, _, tag in candidates:
        if tag == "*":
            continue
        primary = tag.split("-", 1)[0].split("_", 1)[0].strip().lower()
        if primary.isalpha():
            saw_valid_tag = True
        if primary in _SUPPORTED_LOCALES:
            return primary

    return "en" if saw_valid_tag else None


def _preferred_locale(accept_language: str | None) -> str:
    """Return the first supported device language, otherwise English."""
    return _reported_locale(accept_language) or "en"


def _sync_client_locale(user: User, accept_language: str | None) -> None:
    """Remember the language the app reports for background pushes and AI jobs."""
    reported = _reported_locale(accept_language)
    if reported is not None and user.locale != reported:
        user.locale = reported


def _activate_client_timezone(user: User, header_value: str | None) -> None:
    """Use the zone the app reports, else the last one it reported, else UTC."""
    reported = parse_timezone(header_value)
    if reported is not None and user.timezone != reported.key:
        # Remembered for background jobs; flushed with the request's session.
        user.timezone = reported.key
    set_timezone(reported or parse_timezone(user.timezone) or UTC_ZONE)


async def get_current_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials = Security(security),
    db: AsyncSession = Depends(get_db),
    accept_language: str | None = Header(default=None),
    client_timezone: str | None = Header(default=None, alias=TIMEZONE_HEADER),
) -> User:
    """FastAPI dependency to retrieve the authenticated user.

    1. Extracts the Bearer token from the Authorization header.
    2. Validates it via Firebase (supports mock bypasses in development). Every
       sign-in provider (Apple, Google, email/password) yields the same ID
       token shape, so no provider-specific handling is needed here.
    3. Looks up the corresponding user record in the local database.
    4. Auto-creates a new user profile on the fly if this is their first login.
    5. Activates the device's timezone for the request, so "today" and every
       per-day view follow the user's calendar instead of the server clock.
    """
    token = credentials.credentials
    if not token:
        raise AuthException(
            message="Bearer token is missing from the Authorization header.",
            error_code="MISSING_BEARER_TOKEN",
        )

    # Decode and verify the JWT with Firebase Admin SDK
    payload = verify_firebase_token(token)

    firebase_uid = payload.get("uid")
    email = payload.get("email")
    name = payload.get("name")
    locale = _preferred_locale(accept_language)

    if not firebase_uid or not email:
        raise AuthException(
            message="Token payload is missing required Firebase identifiers (uid, email).",
            error_code="MALFORMED_JWT_PAYLOAD",
        )

    user_repo = UserRepository(db)
    user = await user_repo.get_by_firebase_uid(firebase_uid)

    active_or_completed_deletion = await db.scalar(
        select(UserDeletionJob.id)
        .where(
            UserDeletionJob.target_firebase_uid == firebase_uid,
            UserDeletionJob.status.in_(["pending", "running", "partially_failed"]),
        )
        .limit(1)
    )
    if active_or_completed_deletion or (user and user.deletion_in_progress):
        raise CalryException(
            message="Account deletion is in progress or completed.",
            status_code=423,
            error_code="ACCOUNT_DELETION_LOCKED",
        )

    if not user:
        # Check if a user with the same email already exists (e.g. from previous mock runs)
        user = await user_repo.get_by_email(email)
        if user and payload.get("email_verified") is not True:
            # Email/password sign-ups can claim any address before proving they
            # own it. Never hand an existing account to an unverified email.
            raise CalryException(
                message="This email is already registered with another sign-in method.",
                status_code=409,
                error_code="EMAIL_ALREADY_REGISTERED",
            )
        if user:
            # Link the existing user record to the new Firebase UID
            update_data = {"firebase_uid": firebase_uid}
            if name:
                update_data["name"] = name
            user = await user_repo.update(user, update_data)
        else:
            # AUTO-CREATE: first-time login triggers automated local user registration
            user = User(
                firebase_uid=firebase_uid,
                email=email,
                name=name,
                locale=locale,
                daily_calorie_goal=2000,  # Standard baseline recommendation
                goal_type="maintain",
            )
            await user_repo.create(user)
            await db.flush()

    _activate_client_timezone(user, client_timezone)
    _sync_client_locale(user, accept_language)
    set_sentry_user(user.id, request_id=getattr(request.state, "request_id", None))

    if user.access_status != "active":
        expires_at = user.access_restriction_expires_at
        if expires_at and expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=dt.UTC)
        if user.access_status == "suspended" and expires_at and expires_at <= dt.datetime.now(dt.UTC):
            user.access_status = "active"
            user.access_restriction_reason = None
            user.access_restriction_legal_basis = None
            user.access_restricted_at = None
            user.access_restriction_expires_at = None
            user.access_restricted_by_admin_uid = None
            await db.commit()
        else:
            raise CalryException(
                message="Account access is restricted. Contact support to request review.",
                status_code=403,
                error_code="ACCOUNT_ACCESS_RESTRICTED",
                details={
                    "status": user.access_status,
                    "expires_at": expires_at.isoformat() if expires_at else None,
                },
            )

    return user
