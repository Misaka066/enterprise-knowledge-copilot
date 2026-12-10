import uuid
import secrets
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Request, Response, status
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from app.db import get_db
from app.config import settings
from app.deps import AuthContext, get_auth_context
from app.models.user import User
from app.schemas.auth import Token, UserBudgetOut, UserOut
from app.observability.budget import get_user_budget_snapshot
from app.security import create_access_token, verify_password
from app.services.audit_service import record_audit_log
from app.services.login_guard import (
    check_login_allowed,
    record_login_failure,
    record_login_success,
)
from app.api_errors import api_error

router = APIRouter()


@router.post("/login", response_model=Token)
async def login(
    form: OAuth2PasswordRequestForm = Depends(),
    db: AsyncSession = Depends(get_db),
    request: Request = None,  # FastAPI still injects Request/Response; defaults keep unit tests simple.
    response: Response = None,
) -> Token:
    """限流后校验账号；禁用 Demo 时不签发令牌，也不修改既有 Demo 数据。"""
    email = form.username.strip().casefold()
    client_ip = request.client.host if request is not None and request.client else "unknown"
    retry_after = await check_login_allowed(email=email, client_ip=client_ip)
    if retry_after:
        raise api_error(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "login_rate_limited",
            "登录尝试过于频繁，请稍后重试。",
            headers={"Retry-After": str(retry_after)},
        )
    user = await db.scalar(select(User).where(User.email == email))
    # Password verification and Redis waits do not need a database connection.
    # close() releases the read transaction without expiring the loaded user.
    if isinstance(db, AsyncSession):
        await db.close()
    valid = False
    if user is not None and user.is_active and (not user.is_demo or settings.effective_demo_access_enabled):
        try:
            valid = await run_in_threadpool(verify_password, form.password, user.hashed_password)
        except (ValueError, TypeError):
            valid = False
    if not valid:
        retry_after = await record_login_failure(email=email, client_ip=client_ip)
        raise api_error(
            status.HTTP_429_TOO_MANY_REQUESTS if retry_after else status.HTTP_401_UNAUTHORIZED,
            "invalid_credentials",
            "邮箱或密码错误。",
            headers={"Retry-After": str(retry_after)} if retry_after else None,
        )
    await record_login_success(email=email)
    await record_audit_log(
        db,
        actor_id=user.id,
        action="auth.login",
        resource_type="user",
        resource_id=user.id,
        metadata={"email": user.email},
    )
    demo_session_id: str | None = None
    expires_at = None
    if user.is_demo:
        demo_session_id = str(uuid.uuid4())
        expires_at = datetime.now(timezone.utc) + timedelta(
            minutes=settings.demo_session_expire_minutes
        )
    access_token = create_access_token(
        str(user.id),
        user.token_version,
        session_id=demo_session_id,
        expires_at=expires_at,
    )
    csrf_token = secrets.token_urlsafe(32)
    if response is not None:
        response.set_cookie(
            settings.auth_cookie_name,
            access_token,
            max_age=(
                int((expires_at - datetime.now(timezone.utc)).total_seconds())
                if expires_at is not None
                else settings.access_token_expire_minutes * 60
            ),
            httponly=True,
            secure=settings.secure_auth_cookie,
            samesite="lax",
            path="/",
        )
        response.set_cookie(
            settings.csrf_cookie_name,
            csrf_token,
            max_age=settings.access_token_expire_minutes * 60,
            httponly=False,
            secure=settings.secure_auth_cookie,
            samesite="lax",
            path="/",
        )
    return Token(access_token=access_token, csrf_token=csrf_token)


@router.post("/logout")
async def logout(response: Response) -> dict[str, bool]:
    response.delete_cookie(settings.auth_cookie_name, path="/")
    response.delete_cookie(settings.csrf_cookie_name, path="/")
    return {"ok": True}


@router.get("/me", response_model=UserOut)
async def me(context: AuthContext = Depends(get_auth_context)) -> UserOut:
    output = UserOut.model_validate(context.user)
    return output.model_copy(
        update={
            "demo_session_expires_at": context.expires_at if context.is_demo else None,
        }
    )


@router.get("/me/budget", response_model=UserBudgetOut)
async def my_budget(
    context: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
) -> dict:
    return await get_user_budget_snapshot(db, context.user.id)
