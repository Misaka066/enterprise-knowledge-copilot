from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.api_errors import allowlist_error_detail
from app.deps import require_admin
from app.ingestion.redaction import AllowlistError
from app.models.user import User
from app.observability.budget import ModelPricingConfigurationError
from app.schemas.settings import SettingsOut, SettingsUpdate
from app.services.audit_service import record_audit_log
from app.services.settings_service import get_public_settings, update_settings
from app.services.provider_connection_service import (
    ProviderConnectionConfigurationError,
    provider_configuration_error_detail,
)

router = APIRouter()


@router.get("/admin/settings", response_model=SettingsOut)
@router.get("/settings", response_model=SettingsOut, deprecated=True)
async def get_settings_endpoint(
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict:
    return await get_public_settings(db)


@router.put("/admin/settings", response_model=SettingsOut)
@router.put("/settings", response_model=SettingsOut, deprecated=True)
async def update_settings_endpoint(
    payload: SettingsUpdate,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict:
    before_keys = set(payload.model_dump(exclude_unset=True).keys())
    try:
        result = await update_settings(db, payload)
    except ModelPricingConfigurationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc
    except ProviderConnectionConfigurationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=provider_configuration_error_detail(exc),
        ) from exc
    except AllowlistError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=allowlist_error_detail(exc),
        ) from exc
    await record_audit_log(
        db,
        actor_id=user.id,
        action="settings.update",
        resource_type="settings",
        metadata={"changed": sorted(before_keys - {"llm_api_key", "embedding_api_key"})},
        commit=False,
    )
    await db.commit()
    return result
