"""Personal UI preferences. Demo values are scoped to the JWT sid."""
from datetime import datetime, timezone

from fastapi import APIRouter, Depends
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.deps import AuthContext, ensure_demo_capability, get_auth_context
from app.models.user import UserPreference
from app.schemas.preferences import UserPreferencesOut, UserPreferencesUpdate


router = APIRouter()
_HANDLING_KEY = "always_show_handling"


async def _find_preference(
    db: AsyncSession,
    context: AuthContext,
) -> UserPreference | None:
    now = datetime.now(timezone.utc)
    return await db.scalar(
        select(UserPreference).where(
            UserPreference.user_id == context.user.id,
            UserPreference.session_id == (context.demo_session_id or ""),
            UserPreference.key == _HANDLING_KEY,
            or_(UserPreference.expires_at.is_(None), UserPreference.expires_at > now),
        )
    )


@router.get("/users/me/preferences", response_model=UserPreferencesOut)
async def get_preferences(
    context: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
) -> UserPreferencesOut:
    ensure_demo_capability(context, "preferences")
    preference = await _find_preference(db, context)
    return UserPreferencesOut(
        always_show_handling=bool((preference.value or {}).get("enabled", False))
        if preference is not None
        else False,
        expires_at=context.expires_at if context.is_demo else None,
    )


@router.put("/users/me/preferences", response_model=UserPreferencesOut)
async def update_preferences(
    payload: UserPreferencesUpdate,
    context: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
) -> UserPreferencesOut:
    ensure_demo_capability(context, "preferences")
    preference = await _find_preference(db, context)
    if preference is None:
        preference = UserPreference(
            user_id=context.user.id,
            session_id=context.demo_session_id or "",
            key=_HANDLING_KEY,
        )
        db.add(preference)
    preference.value = {"enabled": payload.always_show_handling}
    preference.expires_at = context.expires_at if context.is_demo else None
    await db.commit()
    return UserPreferencesOut(
        always_show_handling=payload.always_show_handling,
        expires_at=context.expires_at if context.is_demo else None,
    )
