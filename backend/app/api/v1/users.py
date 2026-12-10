import uuid

from fastapi import APIRouter, Depends, status
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.deps import require_admin
from app.models.user import User
from app.schemas.user import PasswordReset, UserBudgetOverride, UserCreate, UserOut, UserUpdate
from app.security import hash_password
from app.api_errors import api_error
from app.services.audit_service import record_audit_log

router = APIRouter()


def _validate_role(role: str) -> None:
    if role not in {"admin", "user"}:
        raise api_error(status.HTTP_400_BAD_REQUEST, "invalid_role", "用户角色无效。")


async def _ensure_not_last_active_admin(target: User, db: AsyncSession) -> None:
    """阻止把最后一个启用中的 admin 降权或停用,避免锁死系统管理入口。"""
    if target.role != "admin" or not target.is_active:
        return
    active_admins = await db.scalar(
        select(func.count())
        .select_from(User)
        .where(User.role == "admin", User.is_active.is_(True))
    )
    if int(active_admins or 0) <= 1:
        raise api_error(
            status.HTTP_400_BAD_REQUEST,
            "last_active_admin_required",
            "至少需要保留一个已启用的平台管理员。",
        )


async def _lock_admin_governance(db: AsyncSession) -> None:
    """Serialize role/deactivation decisions across all admin rows."""

    if isinstance(db, AsyncSession):
        await db.execute(select(func.pg_advisory_xact_lock(0x454B4341)))


async def _get_user_for_governance(db: AsyncSession, user_id: uuid.UUID) -> User:
    """REV-110: 取待治理用户行并加行锁（测试桩走 no-lock 路径）。"""

    if isinstance(db, AsyncSession):
        return await db.get(User, user_id, with_for_update=True)
    return await db.get(User, user_id)


@router.get("/users", response_model=list[UserOut])
async def list_users(
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> list[User]:
    rows = await db.scalars(select(User).where(User.is_evaluation_fixture.is_(False)).order_by(User.email.asc()))
    return list(rows)


@router.post("/users", response_model=UserOut, status_code=status.HTTP_201_CREATED)
async def create_user(
    payload: UserCreate,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> User:
    _validate_role(payload.role)
    # Login casefolds the submitted username; a mixed-case local part stored
    # verbatim would never match it again.
    email = str(payload.email).strip().casefold()
    existing = await db.scalar(select(User).where(User.email == email))
    if existing is not None:
        raise api_error(status.HTTP_409_CONFLICT, "user_already_exists", "该邮箱已注册。")
    created = User(
        id=uuid.uuid4(),
        email=email,
        hashed_password=hash_password(payload.password),
        display_name=payload.display_name,
        role=payload.role,
        is_demo=payload.is_demo,
    )
    db.add(created)
    await record_audit_log(
        db,
        actor_id=user.id,
        action="user.created",
        resource_type="user",
        resource_id=created.id,
        metadata={"email": created.email, "role": created.role},
        commit=False,
    )
    await db.commit()
    await db.refresh(created)
    return created


@router.patch("/users/{user_id}", response_model=UserOut)
async def update_user(
    user_id: uuid.UUID,
    payload: UserUpdate,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> User:
    await _lock_admin_governance(db)
    target = await _get_user_for_governance(db, user_id)
    if target is None:
        raise api_error(status.HTTP_404_NOT_FOUND, "user_not_found", "用户不存在。")
    updates = payload.model_dump(exclude_unset=True)
    old_role = target.role
    old_is_active = target.is_active
    token_revoked = False
    if "role" in updates and updates["role"] is not None:
        _validate_role(updates["role"])
        if updates["role"] != "admin":
            await _ensure_not_last_active_admin(target, db)
            # finding-03: 角色从 admin 降为 user 时吊销已签发 token，强制重新登录。
            # token_version 是 deps.get_current_user 的失效原语；降权不清除现有会话
            # 会让一个被降权的 admin 在 token 自然过期前仍能作为普通用户继续操作。
            if old_role == "admin":
                # REV-101: 统一用 DB 端原子自增（与 reset_password 一致），
                # 避免 Python 端 read-modify-write 在未来不经行锁的路径上并发覆盖。
                await db.execute(
                    update(User)
                    .where(User.id == target.id)
                    .values(token_version=User.token_version + 1)
                )
                token_revoked = True
    if updates.get("is_active") is False:
        await _ensure_not_last_active_admin(target, db)
    # finding-11: 显式 allowlist 而非 setattr 循环，避免将来 schema 加字段时
    # 意外 mass-assignment 到 is_demo / token_version 等安全敏感列。UserUpdate
    # 已 extra="forbid"，这里是纵深防御。
    if "display_name" in updates:
        target.display_name = updates["display_name"]
    # REV-102: role 校验分支已排除 None（上方），allowlist 写入也必须排除，
    # 否则 payload {"role": null} 会把 None 赋给 NOT NULL 列导致 commit 时 500。
    if "role" in updates and updates["role"] is not None:
        target.role = updates["role"]
    if "is_active" in updates:
        target.is_active = updates["is_active"]
    action = (
        "user.role_changed"
        if target.role != old_role
        else "user.deactivated"
        if old_is_active and target.is_active is False
        else "user.updated"
    )
    await record_audit_log(
        db,
        actor_id=user.id,
        action=action,
        resource_type="user",
        resource_id=target.id,
        metadata={
            # REV-109: 显式白名单而非 sorted(updates)，避免未来 schema 加敏感
            # 字段时把字段名泄漏进 audit log。
            "changed": sorted(
                k for k in updates
                if k in {"display_name", "role", "is_active"}
            ),
            "old_role": old_role,
            "new_role": target.role,
            "token_revoked": token_revoked,
        },
        commit=False,
    )
    await db.commit()
    await db.refresh(target)
    return target


@router.put("/users/{user_id}/budget", response_model=UserOut)
async def update_user_budget(
    user_id: uuid.UUID,
    payload: UserBudgetOverride,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> User:
    await _lock_admin_governance(db)
    target = await _get_user_for_governance(db, user_id)
    if target is None:
        raise api_error(status.HTTP_404_NOT_FOUND, "user_not_found", "用户不存在。")
    target.daily_budget_override = payload.daily_budget_override
    await record_audit_log(
        db,
        actor_id=user.id,
        action="user.budget_override_updated",
        resource_type="user",
        resource_id=target.id,
        metadata={"has_override": payload.daily_budget_override is not None},
        commit=False,
    )
    await db.commit()
    await db.refresh(target)
    return target


@router.post("/users/{user_id}/reset-password", response_model=UserOut)
async def reset_password(
    user_id: uuid.UUID,
    payload: PasswordReset,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> User:
    # finding-10: 与其他治理变更一致，reset 也走 advisory 锁 + 行锁，避免与
    # role/deactivation 并发时观察中间态。
    await _lock_admin_governance(db)
    target = await _get_user_for_governance(db, user_id)
    if target is None:
        raise api_error(status.HTTP_404_NOT_FOUND, "user_not_found", "用户不存在。")
    target.hashed_password = hash_password(payload.password)
    # 撤销重置前签发的所有 token（deps.get_current_user 校验 ver 声明）。
    # 数据库端原子自增：并发重置不会把两次自增合并成一次。
    await db.execute(
        update(User)
        .where(User.id == target.id)
        .values(token_version=User.token_version + 1)
    )
    await record_audit_log(
        db,
        actor_id=user.id,
        action="user.password_reset",
        resource_type="user",
        resource_id=target.id,
        metadata={"sessions_revoked": True},
        commit=False,
    )
    await db.commit()
    await db.refresh(target)
    return target


@router.patch("/users/{user_id}/deactivate", response_model=UserOut)
async def deactivate_user(
    user_id: uuid.UUID,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> User:
    await _lock_admin_governance(db)
    target = await _get_user_for_governance(db, user_id)
    if target is None:
        raise api_error(status.HTTP_404_NOT_FOUND, "user_not_found", "用户不存在。")
    await _ensure_not_last_active_admin(target, db)
    target.is_active = False
    # finding-03: 停用即吊销已签发 token。虽 deps.get_current_user 已每请求校验
    # is_active，bump 使审计语义统一且避免未来 is_active 检查被绕过后的残留会话。
    # REV-101: 统一用 DB 端原子自增（与 reset_password 一致）。
    await db.execute(
        update(User)
        .where(User.id == target.id)
        .values(token_version=User.token_version + 1)
    )
    await record_audit_log(
        db,
        actor_id=user.id,
        action="user.deactivated",
        resource_type="user",
        resource_id=target.id,
        metadata={"token_revoked": True},
        commit=False,
    )
    await db.commit()
    await db.refresh(target)
    return target
