import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.deps import require_admin
from app.models.user import User
from app.observability.budget import (
    ModelBudgetExceededError,
    ModelPricingConfigurationError,
)
from app.observability.cost_context import (
    CostAttribution,
    reset_cost_attribution,
    set_cost_attribution,
)
from app.schemas.provider_connection import (
    ProviderConnectionCreate,
    ProviderConnectionOut,
    ProviderConnectionTestOut,
    ProviderConnectionTestRequest,
    ProviderConnectionUpdate,
    ProviderCredentialUpdate,
)
from app.services.audit_service import record_audit_log
from app.services.provider_connection_service import (
    ProviderConnectionInUse,
    ProviderConnectionNotFound,
    ProviderCredentialError,
    clear_provider_credential,
    create_provider_connection,
    delete_provider_connection,
    get_provider_connection,
    list_provider_connections,
    provider_connection_metadata,
    set_provider_credential,
    test_provider_connection,
    update_provider_connection,
)

router = APIRouter(prefix="/provider-connections")


def _provider_error(exc: ProviderCredentialError) -> HTTPException:
    messages = {
        "provider_credentials_unavailable": "凭据加密服务不可用，请检查服务器密钥配置。",
        "provider_credential_empty": "API Key 不能为空。",
        "provider_credential_invalid": "已保存凭据无法解密，请联系平台管理员。",
        "provider_capability_unavailable": "该 Provider 不支持所选能力。",
        "provider_connection_read_only": "部署环境连接为只读，不能在页面修改。",
    }
    code = str(exc)
    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        detail={"code": code, "message": messages.get(code, "Provider 配置无效。")},
    )


async def _connection_or_404(db: AsyncSession, connection_id: uuid.UUID):
    try:
        return await get_provider_connection(db, connection_id)
    except ProviderConnectionNotFound as exc:
        raise HTTPException(status_code=404, detail="Provider connection not found") from exc


async def _test_as_admin(
    db: AsyncSession,
    connection,
    user: User,
    *,
    request: ProviderConnectionTestRequest | None = None,
):
    attribution_token = set_cost_attribution(
        CostAttribution(user_id=user.id)
    )
    try:
        return await test_provider_connection(db, connection, request=request)
    finally:
        reset_cost_attribution(attribution_token)


@router.get("", response_model=list[ProviderConnectionOut])
async def list_connections(
    user: User = Depends(require_admin), db: AsyncSession = Depends(get_db)
):
    return await list_provider_connections(db)


@router.post("", response_model=ProviderConnectionOut, status_code=status.HTTP_201_CREATED)
async def create_connection(
    payload: ProviderConnectionCreate,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    try:
        connection = await create_provider_connection(db, payload, user.id)
        await _test_as_admin(db, connection, user)
        await record_audit_log(
            db,
            actor_id=user.id,
            action="provider_connection.created",
            resource_type="provider_connection",
            resource_id=connection.id,
            metadata={"kind": payload.kind, "capabilities": payload.capabilities},
            commit=False,
        )
        await db.commit()
        await db.refresh(connection)
    except ProviderCredentialError as exc:
        raise _provider_error(exc) from exc
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=409,
            detail={"code": "connection_name_exists", "message": "连接名称已存在。"},
        ) from exc
    return provider_connection_metadata(connection)


@router.put("/{connection_id}", response_model=ProviderConnectionOut)
async def update_connection(
    connection_id: uuid.UUID,
    payload: ProviderConnectionUpdate,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    connection = await _connection_or_404(db, connection_id)
    rediscover = "base_url" in payload.model_fields_set
    try:
        await update_provider_connection(db, connection, payload)
        if rediscover:
            await _test_as_admin(db, connection, user)
        await record_audit_log(
            db,
            actor_id=user.id,
            action="provider_connection.updated",
            resource_type="provider_connection",
            resource_id=connection.id,
            metadata={"changed": sorted(payload.model_dump(exclude_unset=True))},
            commit=False,
        )
        await db.commit()
        await db.refresh(connection)
    except ProviderCredentialError as exc:
        raise _provider_error(exc) from exc
    return provider_connection_metadata(connection)


@router.post("/{connection_id}/credentials", response_model=ProviderConnectionOut)
async def replace_connection_credential(
    connection_id: uuid.UUID,
    payload: ProviderCredentialUpdate,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    connection = await _connection_or_404(db, connection_id)
    try:
        await set_provider_credential(db, connection, payload.api_key.get_secret_value())
        await _test_as_admin(db, connection, user)
        await record_audit_log(
            db,
            actor_id=user.id,
            action="provider_connection.credential_replaced",
            resource_type="provider_connection",
            resource_id=connection.id,
            metadata={},
            commit=False,
        )
        await db.commit()
        await db.refresh(connection)
    except ProviderCredentialError as exc:
        raise _provider_error(exc) from exc
    return provider_connection_metadata(connection)


@router.delete("/{connection_id}/credentials", response_model=ProviderConnectionOut)
async def delete_connection_credential(
    connection_id: uuid.UUID,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    connection = await _connection_or_404(db, connection_id)
    try:
        await clear_provider_credential(db, connection)
        await record_audit_log(
            db,
            actor_id=user.id,
            action="provider_connection.credential_deleted",
            resource_type="provider_connection",
            resource_id=connection.id,
            metadata={},
            commit=False,
        )
        await db.commit()
        await db.refresh(connection)
    except ProviderCredentialError as exc:
        raise _provider_error(exc) from exc
    return provider_connection_metadata(connection)


@router.post("/{connection_id}/test", response_model=ProviderConnectionTestOut)
async def test_connection(
    connection_id: uuid.UUID,
    payload: ProviderConnectionTestRequest | None = None,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    connection = await _connection_or_404(db, connection_id)
    try:
        result = await _test_as_admin(db, connection, user, request=payload)
        await record_audit_log(
            db,
            actor_id=user.id,
            action="provider_connection.tested",
            resource_type="provider_connection",
            resource_id=connection.id,
            metadata={"status": result.status},
            commit=False,
        )
        await db.commit()
        return result
    except ModelBudgetExceededError as exc:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={
                "code": exc.code,
                "message": "Provider 检测预算已用尽，请稍后再试或调整预算。",
            },
        ) from exc
    except ModelPricingConfigurationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "code": exc.code,
                "message": "Provider 检测缺少可用的成本计价配置。",
            },
        ) from exc
    except ProviderCredentialError as exc:
        raise _provider_error(exc) from exc


@router.delete("/{connection_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_connection(
    connection_id: uuid.UUID,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    connection = await _connection_or_404(db, connection_id)
    try:
        await delete_provider_connection(db, connection)
        await record_audit_log(
            db,
            actor_id=user.id,
            action="provider_connection.deleted",
            resource_type="provider_connection",
            resource_id=connection.id,
            metadata={},
            commit=False,
        )
        await db.commit()
    except ProviderConnectionInUse as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "connection_in_use",
                "message": "连接正在使用中，不能删除。",
                "references": exc.references,
            },
        ) from exc
    except ProviderCredentialError as exc:
        raise _provider_error(exc) from exc
    return None
