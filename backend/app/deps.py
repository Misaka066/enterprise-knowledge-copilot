"""依赖注入:当前用户、角色校验、KB 权限校验。"""
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

import jwt
from fastapi import Cookie, Depends, status
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.models.permission import Permission
from app.models.user import User
from app.models.knowledge_base import KnowledgeBase
from app.models.workspace import WorkspaceMember
from app.security import decode_token
from app.api_errors import api_error
from app.config import settings
from app.services.demo_scope import resolve_demo_scope

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/v1/auth/login", auto_error=False)


@dataclass(frozen=True)
class AuthContext:
    """Authenticated identity plus the short-lived demo session boundary."""

    user: User
    demo_session_id: str | None
    expires_at: datetime

    @property
    def is_demo(self) -> bool:
        # ORM users always expose this column.  The fallback keeps internal
        # callers using narrow user-shaped test doubles on the non-demo path;
        # authentication itself still rejects malformed demo credentials.
        return bool(getattr(self.user, "is_demo", False))


DEMO_CAPABILITIES = frozenset(
    {"assistant", "citation", "feedback", "preferences", "simulated_agent"}
)

_CRED_EXC = api_error(
    status.HTTP_401_UNAUTHORIZED,
    "invalid_credentials",
    "登录凭据无效或已过期，请重新登录。",
    headers={"WWW-Authenticate": "Bearer"},
)


async def get_auth_context(
    token: str | None = Depends(oauth2_scheme),
    access_cookie: str | None = Cookie(default=None, alias=settings.auth_cookie_name),
    db: AsyncSession = Depends(get_db),
) -> AuthContext:
    """认证 Bearer 或 Cookie；复核停用、token版本与 Demo 开关，拒绝失效身份。

    显式 Bearer 优先且失败不回退 Cookie，避免在不同用户身份之间静默切换。
    仅查询身份，不提交事务；资源访问和模型费用权限由后续依赖另行校验。
    """
    try:
        # Explicit Bearer credentials win over a browser access cookie. A stale
        # cookie must not mask a valid API token, and a bad Bearer must not fall
        # back to a different cookie identity.
        bearer = token.strip() if isinstance(token, str) and token.strip() else None
        cookie = (
            access_cookie.strip()
            if isinstance(access_cookie, str) and access_cookie.strip()
            else None
        )
        credential = bearer if bearer is not None else cookie
        if not credential:
            raise _CRED_EXC
        payload = decode_token(credential)
        subject = payload.get("sub")
        if subject is None:
            raise _CRED_EXC
        user_id = uuid.UUID(subject)
        token_version = int(payload["ver"])
        raw_expiry = payload["exp"]
        expiry = datetime.fromtimestamp(float(raw_expiry), tz=timezone.utc)
        raw_sid = payload.get("sid")
        session_id = str(raw_sid) if raw_sid is not None else None
        if session_id is not None:
            # Session IDs are opaque but generated as UUIDs. Rejecting malformed
            # values keeps resource predicates simple and avoids cache-key abuse.
            uuid.UUID(session_id)
    except (jwt.PyJWTError, ValueError, TypeError):
        raise _CRED_EXC

    user = await db.get(User, user_id)
    if user is None or not user.is_active:
        raise _CRED_EXC
    # 密码重置会自增 token_version，重置前签发的 token 立即失效。
    if token_version != user.token_version:
        raise _CRED_EXC
    # 每次认证复核访问开关，让切换配置前签发的 Demo token 同样失效。
    if user.is_demo and not settings.effective_demo_access_enabled:
        raise _CRED_EXC
    if user.is_demo and not session_id:
        raise _CRED_EXC
    return AuthContext(
        user=user,
        demo_session_id=session_id,
        expires_at=expiry,
    )


async def get_current_user(
    token: str | None = Depends(oauth2_scheme),
    access_cookie: str | None = Cookie(
        default=None,
        alias=settings.auth_cookie_name,
    ),
    db: AsyncSession = Depends(get_db),
) -> User:
    """Compatibility boundary for routes and direct callers needing only a user."""

    return (
        await get_auth_context(
            token=token,
            access_cookie=access_cookie,
            db=db,
        )
    ).user


def ensure_demo_capability(context: AuthContext, capability: str) -> None:
    if context.is_demo and capability not in DEMO_CAPABILITIES:
        raise api_error(
            status.HTTP_403_FORBIDDEN,
            "demo_capability_denied",
            "演示会话不支持此操作。",
        )


async def require_not_demo(
    context: AuthContext = Depends(get_auth_context),
) -> User:
    ensure_demo_capability(context, "non_demo")
    return context.user


async def require_admin(user: User = Depends(get_current_user)) -> User:
    """要求非 Demo 的平台管理员；无权返回 403，不访问或修改会话资源。

    保留稳定用户依赖供旧调用方覆盖，不允许 Demo 借管理员角色扩大能力。
    """

    if user.role != "admin" or getattr(user, "is_demo", False):
        raise api_error(
            status.HTTP_403_FORBIDDEN,
            "admin_required",
            "需要平台管理员权限。",
        )
    return user


async def accessible_kb_ids(user: User, db: AsyncSession) -> list[uuid.UUID] | None:
    """返回用户可访问的 KB id 列表;admin 返回 None 表示不限。"""
    if getattr(user, "is_demo", False):
        scope = await resolve_demo_scope(db, user.id)
        return [scope.knowledge_base_id] if scope is not None else []
    if user.role == "admin":
        return None
    rows = await db.scalars(
        select(Permission.knowledge_base_id)
        .join(KnowledgeBase, KnowledgeBase.id == Permission.knowledge_base_id)
        .join(WorkspaceMember, WorkspaceMember.workspace_id == KnowledgeBase.workspace_id)
        .where(Permission.user_id == user.id, WorkspaceMember.user_id == user.id)
    )
    return list(rows)


async def require_kb_permission(
    kb_id: uuid.UUID,
    user: User,
    db: AsyncSession,
    levels: tuple[str, ...] = ("read", "write", "owner"),
) -> None:
    """校验用户对指定 KB 是否有权限,无权则抛 403。"""
    if getattr(user, "is_demo", False):
        if "read" not in levels:
            raise api_error(
                status.HTTP_403_FORBIDDEN,
                "demo_read_only",
                "演示会话只能读取演示知识库。",
            )
        scope = await resolve_demo_scope(db, user.id)
        if scope is None or scope.knowledge_base_id != kb_id:
            raise api_error(
                status.HTTP_403_FORBIDDEN,
                "knowledge_base_access_denied",
                "演示会话只能读取演示知识库。",
            )
        return
    if user.role == "admin":
        return
    # 迁移后所有 KB 均有 workspace；测试桩/历史数据缺失时保留原权限路径。
    kb = await db.get(KnowledgeBase, kb_id)
    if kb is not None and kb.workspace_id is not None:
        member = await db.scalar(
            select(WorkspaceMember).where(
                WorkspaceMember.workspace_id == kb.workspace_id,
                WorkspaceMember.user_id == user.id,
            )
        )
        if member is None:
            raise api_error(
                status.HTTP_403_FORBIDDEN,
                "workspace_access_denied",
                "您没有该工作区的访问权限。",
            )
    perm = await db.scalar(
        select(Permission).where(
            Permission.user_id == user.id,
            Permission.knowledge_base_id == kb_id,
        )
    )
    if perm is None or perm.level not in levels:
        raise api_error(
            status.HTTP_403_FORBIDDEN,
            "knowledge_base_access_denied",
            "您没有执行此知识库操作所需的权限。",
        )


async def require_kb_ai_consume(
    kb_id: uuid.UUID,
    user: User,
    db: AsyncSession,
) -> None:
    """要求知识库读取权限及独立 AI 消费授权，无授权返回 403。

    评测与检索诊断虽不修改知识库，也可能产生模型费用；write 权限不隐含
    消费权限。平台管理员沿用全局授权；本函数不预留预算、不提交事务。
    """

    await require_kb_permission(kb_id, user, db)
    if user.role == "admin":
        return
    permission = await db.scalar(
        select(Permission).where(
            Permission.user_id == user.id,
            Permission.knowledge_base_id == kb_id,
        )
    )
    if permission is None or not bool(getattr(permission, "can_consume_ai", False)):
        raise api_error(
            status.HTTP_403_FORBIDDEN,
            "ai_consume_permission_required",
            "需要单独的 AI 消费权限才能运行此操作。",
        )
