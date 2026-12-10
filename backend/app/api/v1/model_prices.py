import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.deps import require_admin
from app.models.model_price import ModelPriceQuote
from app.models.user import User
from app.schemas.model_price import (
    ManualModelPriceCreate,
    ModelPriceApprove,
    ModelPriceQuoteOut,
    ModelPriceSyncOut,
)
from app.services.audit_service import record_audit_log
from app.services.model_price_service import (
    ModelPriceError,
    approve_quote,
    create_manual_quote,
    list_quotes,
    reject_quote,
    sync_models_dev_candidates,
)

router = APIRouter(prefix="/model-prices")


def _error(exc: ModelPriceError) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        detail={"code": exc.code, "message": exc.message},
    )


async def _quote_or_404(db: AsyncSession, quote_id: uuid.UUID) -> ModelPriceQuote:
    quote = await db.get(ModelPriceQuote, quote_id)
    if quote is None:
        raise HTTPException(status_code=404, detail="Model price quote not found")
    return quote


@router.get("", response_model=list[ModelPriceQuoteOut])
async def get_model_prices(
    connection_id: uuid.UUID | None = None,
    model: str | None = None,
    capability: str | None = None,
    quote_status: str | None = Query(default=None, alias="status"),
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    return await list_quotes(
        db,
        connection_id=connection_id,
        model=model,
        capability=capability,
        status=quote_status,
    )


@router.post("/sync", response_model=ModelPriceSyncOut)
async def sync_model_prices(
    user: User = Depends(require_admin), db: AsyncSession = Depends(get_db)
):
    try:
        result = await sync_models_dev_candidates(db)
        await record_audit_log(
            db,
            actor_id=user.id,
            action="model_prices.synced",
            resource_type="model_price_catalog",
            metadata=result.model_dump(),
            commit=False,
        )
        await db.commit()
        return result
    except ModelPriceError as exc:
        raise _error(exc) from exc


@router.post("/manual", response_model=ModelPriceQuoteOut, status_code=201)
async def add_manual_model_price(
    payload: ManualModelPriceCreate,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    try:
        quote = await create_manual_quote(db, payload)
        await record_audit_log(
            db,
            actor_id=user.id,
            action="model_price.created",
            resource_type="model_price_quote",
            resource_id=quote.id,
            metadata={"model": quote.model, "capability": quote.capability},
            commit=False,
        )
        await db.commit()
        await db.refresh(quote)
        return quote
    except ModelPriceError as exc:
        raise _error(exc) from exc


@router.post("/{quote_id}/approve", response_model=ModelPriceQuoteOut)
async def approve_model_price(
    quote_id: uuid.UUID,
    payload: ModelPriceApprove,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    try:
        quote = await approve_quote(
            db,
            await _quote_or_404(db, quote_id),
            actor_id=user.id,
            fx_rate_to_usd=payload.fx_rate_to_usd,
        )
        await record_audit_log(
            db,
            actor_id=user.id,
            action="model_price.approved",
            resource_type="model_price_quote",
            resource_id=quote.id,
            metadata={"model": quote.model, "capability": quote.capability},
            commit=False,
        )
        await db.commit()
        await db.refresh(quote)
        return quote
    except ModelPriceError as exc:
        raise _error(exc) from exc


@router.post("/{quote_id}/reject", response_model=ModelPriceQuoteOut)
async def reject_model_price(
    quote_id: uuid.UUID,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    try:
        quote = await reject_quote(db, await _quote_or_404(db, quote_id))
        await record_audit_log(
            db,
            actor_id=user.id,
            action="model_price.rejected",
            resource_type="model_price_quote",
            resource_id=quote.id,
            metadata={},
            commit=False,
        )
        await db.commit()
        await db.refresh(quote)
        return quote
    except ModelPriceError as exc:
        raise _error(exc) from exc
