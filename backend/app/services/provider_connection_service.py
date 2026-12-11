"""Provider 连接池深模块：集中处理凭据、连接检测与运行时解析。"""
import base64
import hashlib
import hmac
import ipaddress
import logging
import uuid
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

import httpx
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.provider_connection import ProviderConnection
from app.models.setting import AppSetting
from app.models.workspace import WorkspaceAiPolicy
from app.observability.budget import ModelPricingConfigurationError, output_token_cap
from app.providers.dialect import (
    build_provider_probe,
    connection_kind_for_runtime,
    parse_provider_probe,
    runtime_provider_for_kind,
    validate_provider_capabilities,
)
from app.providers.gateway import ProviderCallContext, ProviderGateway, provider_gateway
from app.schemas.provider_connection import (
    ProviderConnectionCreate,
    ProviderConnectionOut,
    ProviderConnectionTestOut,
    ProviderConnectionTestRequest,
    ProviderConnectionUpdate,
)

logger = logging.getLogger(__name__)


class ProviderCredentialError(RuntimeError):
    """Raised when encrypted provider credentials cannot be used safely."""

    def __init__(self, code: str, *, capability: str | None = None) -> None:
        self.code = code
        self.capability = capability
        super().__init__(code)


class ProviderCredentialVault:
    """Small interface over versioned, fail-closed provider credential encryption."""

    def _cipher(self) -> Fernet:
        configured_key = settings.provider_credentials_encryption_key.strip()
        if configured_key:
            try:
                return Fernet(configured_key.encode("ascii"))
            except (UnicodeEncodeError, ValueError) as exc:
                raise ProviderCredentialError("provider_credentials_unavailable") from exc
        if not settings.debug:
            raise ProviderCredentialError("provider_credentials_unavailable")
        # Debug-only fallback. The previous implementation derived the encryption
        # key from jwt_secret — a key-separation violation: anyone holding a
        # signed JWT could reverse the derivation and decrypt stored provider
        # credentials. We now derive from a fixed, public debug seed. This is
        # acceptable in debug because (a) debug mode is never safe for production
        # data and (b) Settings.validate_production_safety requires an explicit
        # PROVIDER_CREDENTIALS_ENCRYPTION_KEY when debug=False. The seed is
        # domain-separated so ciphertexts encrypted under this fallback can be
        # identified and force-rotated on deployment.
        logger.warning(
            "ProviderCredentialVault is using the debug-only derived key; "
            "stored credentials are NOT confidential. Set "
            "PROVIDER_CREDENTIALS_ENCRYPTION_KEY for any non-local deployment."
        )
        derived = hashlib.sha256(_DEBUG_FALLBACK_SEED).digest()
        return Fernet(base64.urlsafe_b64encode(derived))

    def seal(self, api_key: str) -> str:
        value = api_key.strip()
        if not value:
            raise ProviderCredentialError("provider_credential_empty")
        return f"v1:{self._cipher().encrypt(value.encode()).decode('ascii')}"

    def open(self, ciphertext: str) -> str:
        version, separator, payload = ciphertext.partition(":")
        if version != "v1" or not separator or not payload:
            raise ProviderCredentialError("provider_credential_invalid")
        try:
            value = self._cipher().decrypt(payload.encode("ascii")).decode().strip()
            if not value:
                raise ProviderCredentialError("provider_credential_empty")
            return value
        except (InvalidToken, UnicodeEncodeError, UnicodeDecodeError, ValueError) as exc:
            raise ProviderCredentialError("provider_credential_invalid") from exc


class ProviderConnectionNotFound(RuntimeError):
    pass


class ProviderConnectionInUse(RuntimeError):
    def __init__(self, references: list[str]) -> None:
        self.references = references
        super().__init__("connection_in_use")


class ProviderConnectionConfigurationError(RuntimeError):
    """A selected connection cannot safely provide the requested capability."""

    def __init__(self, code: str, capability: str) -> None:
        self.code = code
        self.capability = capability
        super().__init__(code)


_CONFIGURATION_ERROR_MESSAGES = {
    "provider_connection_not_found": "所选 Provider 连接不存在。",
    "provider_connection_not_ready": "所选 Provider 连接尚未通过可用性检测。",
    "provider_capability_mismatch": "所选 Provider 连接不支持目标能力。",
}

_EXTERNALLY_BILLED_PROBE_KINDS = frozenset(
    {"openai_compatible", "ark_multimodal", "cohere"}
)
# Deployment connections use ``environment`` as their credential source even
# for local routes.  These dialects intentionally do not require an API key;
# every externally authenticated route must fail closed when its configured
# environment secret is absent.
_ENVIRONMENT_NO_AUTH_KINDS = frozenset({"dev", "ollama", "local_bge"})
# Static, public seed used only when debug=True and no explicit encryption key is
# configured. Domain-separated ("v1:debug-only") so future rotations can detect
# and force-rekey any ciphertext produced under this fallback.
_DEBUG_FALLBACK_SEED = b"provider-credentials:v1:debug-only:ekc"
# A live probe is deliberately tiny, but an unknown Provider may bill per request.
# Reserve one cent when no approved quote exists so the call is never unmetered.
_PROVIDER_PROBE_FALLBACK_REQUEST_PRICE_USD = 0.01

# Loopback / link-local / metadata endpoints must never receive a stored API key
# during a provider probe. Allowlist covers RFC1918, loopback, link-local
# (incl. cloud metadata 169.254.169.254), CG-NAT, and unspecified addresses.
_PROBE_BLOCKED_NETWORKS: tuple[ipaddress._BaseNetwork, ...] = tuple(
    ipaddress.ip_network(value, strict=False)
    for value in (
        "0.0.0.0/8",
        "10.0.0.0/8",
        "100.64.0.0/10",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "172.16.0.0/12",
        "192.0.0.0/24",
        "192.168.0.0/16",
        "198.18.0.0/15",
        "224.0.0.0/4",
        "240.0.0.0/4",
        "::1/128",
        "fc00::/7",
        "fe80::/10",
    )
)
_PROBE_ALLOWED_SCHEMES = frozenset({"https"})


class ProviderProbeTargetError(ValueError):
    """Raised when a provider base_url is unsafe to receive stored credentials."""


def _validate_probe_base_url(base_url: str) -> None:
    """Block base_urls that would let a stored API key leave the trust boundary.

    Only https to globally routable hosts is allowed. Loopback, private,
    link-local (cloud metadata), multicast, and reserved ranges are blocked.
    Hostnames are resolved to guard against DNS-rebinding to a private IP.
    """
    parsed = urlparse(base_url.strip())
    if parsed.scheme.lower() not in _PROBE_ALLOWED_SCHEMES:
        raise ProviderProbeTargetError("provider_probe_url_scheme")
    hostname = parsed.hostname
    if not hostname:
        raise ProviderProbeTargetError("provider_probe_url_host")
    lowered = hostname.lower()
    if lowered in {"localhost", "localhost.localdomain"} or lowered.endswith(".localhost"):
        raise ProviderProbeTargetError("provider_probe_url_host")
    try:
        address = ipaddress.ip_address(lowered)
    except ValueError:
        address = None
    if address is not None:
        for network in _PROBE_BLOCKED_NETWORKS:
            if address in network:
                raise ProviderProbeTargetError("provider_probe_url_private")
        if not address.is_global:
            raise ProviderProbeTargetError("provider_probe_url_private")


def provider_configuration_error_detail(
    exc: ProviderConnectionConfigurationError,
) -> dict[str, str]:
    return {
        "code": exc.code,
        "message": _CONFIGURATION_ERROR_MESSAGES.get(exc.code, "Provider 配置无效。"),
    }


def provider_runtime_error_detail(
    exc: ProviderConnectionConfigurationError | ProviderCredentialError,
) -> dict[str, str | None]:
    """Safe, actionable detail shared by preflight and durable turn failures."""
    capability = exc.capability
    label = {"llm": "回答模型", "embedding": "检索模型", "vision": "视觉模型", "ocr": "文字识别"}.get(
        capability, "模型"
    )
    detail = (
        provider_configuration_error_detail(exc)["message"]
        if isinstance(exc, ProviderConnectionConfigurationError)
        else "Provider 凭据不可用。"
    )
    return {
        "code": exc.code, "capability": capability,
        "message": f"{label}暂不可用：{detail}请联系平台管理员检查连接配置并通过检测后重试。",
    }


def provider_connection_metadata(connection: Any) -> ProviderConnectionOut:
    api_key_configured = bool(connection.credential_ciphertext)
    if connection.credential_source == "environment":
        api_key_configured = bool(_environment_secret(connection.environment_key_name))
    has_discovery_fields = hasattr(connection, "discovered_models") and hasattr(
        connection, "verified_models"
    )
    discovered_models = list(getattr(connection, "discovered_models", None) or [])
    verified_models = list(getattr(connection, "verified_models", None) or [])
    if not has_discovery_fields:
        verified_models = list(getattr(connection, "available_models", None) or [])
    available_models = _merge_models(discovered_models, verified_models)
    # Compatibility for objects built by older tests and rolling deployments.
    if not available_models:
        available_models = list(getattr(connection, "available_models", None) or [])
    return ProviderConnectionOut(
        id=connection.id,
        name=connection.name,
        kind=connection.kind,
        base_url=connection.base_url,
        capabilities=list(connection.capabilities or []),
        status=connection.status,
        api_key_configured=api_key_configured,
        api_key_hint=connection.api_key_hint,
        credential_source=connection.credential_source,
        available_models=available_models,
        discovered_models=discovered_models,
        verified_models=verified_models,
        model_discovery_status=getattr(connection, "model_discovery_status", "untested"),
        model_discovery_message=getattr(connection, "model_discovery_message", None),
        models_refreshed_at=getattr(connection, "models_refreshed_at", None),
        catalog_provider_id=getattr(connection, "catalog_provider_id", None),
        environment_synced=(
            connection.credential_source == "environment"
            and bool(getattr(connection, "configuration_fingerprint", None))
        ),
        last_tested_at=connection.last_tested_at,
        last_test_message=connection.last_test_message,
        is_read_only=bool(connection.is_read_only),
        created_at=connection.created_at,
        updated_at=connection.updated_at,
        created_by_id=getattr(connection, "created_by", None),
    )


def _merge_models(*groups: list[str]) -> list[str]:
    return sorted({str(model).strip() for group in groups for model in group if str(model).strip()})


def _environment_secret(name: str | None) -> str:
    return str(getattr(settings, name or "", "") or "").strip()


def _environment_specs() -> list[dict[str, Any]]:
    values = [
        {
            "name": "部署环境 · 生成模型",
            "capability": "llm",
            "provider": settings.llm_provider,
            "base_url": settings.llm_base_url,
            "environment_key_name": "llm_api_key",
            "catalog_provider_id": settings.llm_catalog_provider_id or None,
            "model": settings.llm_model,
        },
        {
            "name": "部署环境 · Embedding",
            "capability": "embedding",
            "provider": settings.embedding_provider,
            "base_url": settings.embedding_base_url,
            "environment_key_name": "embedding_api_key",
            "catalog_provider_id": settings.embedding_catalog_provider_id or None,
            "model": settings.embedding_model,
        },
    ]
    if settings.rerank_provider != "none":
        values.append(
            {
                "name": "部署环境 · Reranker",
                "capability": "rerank",
                "provider": settings.rerank_provider,
                "base_url": settings.rerank_base_url,
                "environment_key_name": "rerank_api_key",
                "catalog_provider_id": settings.rerank_catalog_provider_id or None,
                "model": settings.rerank_model,
            }
        )
    return values


def _environment_fingerprint(spec: dict[str, Any]) -> str:
    secret = _environment_secret(str(spec["environment_key_name"]))
    values = {**spec}
    if spec.get("provider") == "dev":
        values["base_url"] = ""
    message = "\x1f".join(
        str(values.get(key) or "")
        for key in ("name", "provider", "base_url", "capability", "catalog_provider_id")
    )
    key = (settings.provider_credentials_encryption_key or settings.jwt_secret).encode()
    return hmac.new(key, f"{message}\x1f{secret}".encode(), hashlib.sha256).hexdigest()


async def sync_environment_connections(db: AsyncSession) -> list[ProviderConnection]:
    """Idempotently refresh read-only deployment connections on every process start."""

    await db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": 714150015})
    synced: list[ProviderConnection] = []
    specs = _environment_specs()
    for spec in specs:
        connection = await db.scalar(
            select(ProviderConnection).where(ProviderConnection.name == spec["name"])
        )
        fingerprint = _environment_fingerprint(spec)
        kind = connection_kind_for_runtime(str(spec["provider"]), str(spec["capability"]))
        effective_base_url = "" if kind == "dev" else str(spec["base_url"] or "")
        dev_models = [
            settings.llm_model
            if spec["capability"] == "llm"
            else settings.embedding_model
        ]
        if connection is None:
            connection = ProviderConnection(
                name=spec["name"],
                kind=kind,
                base_url=effective_base_url,
                capabilities=[spec["capability"]],
                credential_source="environment",
                environment_key_name=spec["environment_key_name"],
                is_read_only=True,
                catalog_provider_id=spec["catalog_provider_id"],
                configuration_fingerprint=fingerprint,
                status="ready" if kind == "dev" else "untested",
                available_models=dev_models,
                verified_models=dev_models,
                discovered_models=[],
                model_discovery_status="unsupported",
                model_discovery_message="部署环境连接不支持供应商模型发现，仅展示配置模型。",
                last_test_message=(
                    "演示连接可用，但不会调用真实模型。" if kind == "dev" else None
                ),
            )
            db.add(connection)
        else:
            changed = connection.configuration_fingerprint != fingerprint
            connection.kind = kind
            connection.base_url = effective_base_url
            connection.capabilities = [str(spec["capability"])]
            connection.credential_source = "environment"
            connection.environment_key_name = str(spec["environment_key_name"])
            connection.catalog_provider_id = spec["catalog_provider_id"]
            connection.configuration_fingerprint = fingerprint
            connection.is_read_only = True
            if kind == "dev":
                connection.status = "ready"
                connection.available_models = dev_models
                connection.verified_models = dev_models
                connection.last_test_message = "演示连接可用，但不会调用真实模型。"
            elif changed:
                connection.status = "untested"
                connection.verified_models = dev_models
                connection.available_models = _merge_models(
                    list(getattr(connection, "discovered_models", None) or []), dev_models
                )
                connection.last_test_message = "部署配置已变化，请重新检测连接。"
            connection.model_discovery_status = "unsupported"
            connection.model_discovery_message = (
                "部署环境连接不支持供应商模型发现，仅展示配置模型。"
            )
        synced.append(connection)
    # Python-side UUID defaults are assigned during flush.  Global settings must
    # never persist the string "None" for a connection created in this startup.
    await db.flush()
    global_row = (
        await db.scalar(select(AppSetting).where(AppSetting.key == "global"))
        if isinstance(db, AsyncSession)
        else None
    )
    if global_row is not None:
        values = dict(global_row.value or {})
        changed = False
        for spec, connection in zip(specs, synced, strict=True):
            capability = str(spec["capability"])
            connection_key = f"{capability}_connection_id"
            selected = values.get(connection_key)
            if selected and str(selected) != str(connection.id):
                continue
            desired = {
                connection_key: str(connection.id),
                f"{capability}_provider": str(spec["provider"]),
                f"{capability}_base_url": (
                    "" if connection.kind == "dev" else str(spec["base_url"] or "")
                ),
                f"{capability}_model": str(spec["model"]),
            }
            for key, value in desired.items():
                if values.get(key) != value:
                    values[key] = value
                    changed = True
        if changed:
            global_row.value = values
    await db.flush()
    return synced


def resolve_connection_runtime(
    connection: ProviderConnection,
    capability: str,
    *,
    vault: ProviderCredentialVault | None = None,
) -> dict[str, Any]:
    if capability not in set(connection.capabilities or []):
        raise ProviderCredentialError(
            "provider_capability_unavailable", capability=capability
        )
    api_key = ""
    if connection.credential_source == "database":
        if not connection.credential_ciphertext:
            raise ProviderCredentialError(
                "provider_credentials_unavailable", capability=capability
            )
        try:
            api_key = (vault or ProviderCredentialVault()).open(
                connection.credential_ciphertext
            )
        except ProviderCredentialError as exc:
            raise ProviderCredentialError(exc.code, capability=capability) from exc
    elif connection.credential_source == "environment":
        api_key = _environment_secret(connection.environment_key_name)
        if not api_key and connection.kind not in _ENVIRONMENT_NO_AUTH_KINDS:
            raise ProviderCredentialError(
                "provider_credentials_unavailable", capability=capability
            )
    prefix = capability
    runtime = {
        f"{prefix}_connection_id": str(connection.id),
        f"{prefix}_provider": runtime_provider_for_kind(connection.kind, capability),
        f"{prefix}_base_url": connection.base_url,
        f"{prefix}_api_key": api_key,
        f"{prefix}_available_models": list(
            getattr(connection, "available_models", None) or []
        ),
    }
    if capability == "llm":
        runtime["provider_connection_id"] = str(connection.id)
    return runtime


async def get_provider_connection(db: AsyncSession, connection_id: uuid.UUID) -> ProviderConnection:
    connection = await db.get(ProviderConnection, connection_id)
    if connection is None:
        raise ProviderConnectionNotFound(str(connection_id))
    return connection


async def require_ready_provider_connection(
    db: AsyncSession,
    connection_id: uuid.UUID,
    capability: str,
) -> ProviderConnection:
    """Resolve the only connection state that runtime callers may use."""

    connection = await db.get(ProviderConnection, connection_id)
    if connection is None:
        raise ProviderConnectionConfigurationError(
            "provider_connection_not_found", capability
        )
    if connection.status != "ready":
        raise ProviderConnectionConfigurationError(
            "provider_connection_not_ready", capability
        )
    if capability not in set(connection.capabilities or []):
        raise ProviderConnectionConfigurationError(
            "provider_capability_mismatch", capability
        )
    return connection


async def list_provider_connections(db: AsyncSession) -> list[ProviderConnectionOut]:
    rows = (
        await db.scalars(select(ProviderConnection).order_by(ProviderConnection.name))
    ).all()
    return [provider_connection_metadata(row) for row in rows]


async def create_provider_connection(
    db: AsyncSession, payload: ProviderConnectionCreate, actor_id: uuid.UUID
) -> ProviderConnection:
    try:
        validate_provider_capabilities(payload.kind, list(payload.capabilities))
    except ValueError as exc:
        raise ProviderCredentialError("provider_capability_unavailable") from exc
    secret = payload.api_key.get_secret_value().strip() if payload.api_key else ""
    connection = ProviderConnection(
        name=payload.name,
        kind=payload.kind,
        base_url=payload.base_url,
        capabilities=list(dict.fromkeys(payload.capabilities)),
        catalog_provider_id=payload.catalog_provider_id or None,
        credential_ciphertext=ProviderCredentialVault().seal(secret) if secret else None,
        api_key_hint=secret[-4:] if secret else None,
        credential_source="database" if secret else "none",
        status="ready" if payload.kind == "dev" else "untested",
        available_models=(
            ["dev-llm", "dev-embedding"] if payload.kind == "dev" else []
        ),
        verified_models=(
            ["dev-llm", "dev-embedding"] if payload.kind == "dev" else []
        ),
        discovered_models=[],
        model_discovery_status="unsupported" if payload.kind == "dev" else "untested",
        model_discovery_message=(
            "演示连接不支持供应商模型发现。" if payload.kind == "dev" else None
        ),
        created_by=actor_id,
    )
    db.add(connection)
    await db.flush()
    return connection


async def update_provider_connection(
    db: AsyncSession, connection: ProviderConnection, payload: ProviderConnectionUpdate
) -> ProviderConnection:
    if connection.is_read_only:
        raise ProviderCredentialError("provider_connection_read_only")
    values = payload.model_dump(exclude_unset=True)
    capabilities = values.get("capabilities", connection.capabilities)
    try:
        validate_provider_capabilities(connection.kind, list(capabilities))
    except ValueError as exc:
        raise ProviderCredentialError("provider_capability_unavailable") from exc
    # finding-18: explicit allowlist instead of bulk setattr. Bulk assignment
    # would let any future field added to ProviderConnectionUpdate (including
    # sensitive ones like status / credential_ciphertext / verified_models)
    # bypass the state machine guards in set_provider_credential and
    # clear_provider_credential.
    if "name" in values:
        connection.name = str(values["name"]).strip()
    if "base_url" in values:
        connection.base_url = str(values["base_url"]).strip()
    if "capabilities" in values:
        connection.capabilities = list(values["capabilities"])
    if "catalog_provider_id" in values:
        raw_catalog = values["catalog_provider_id"]
        connection.catalog_provider_id = (
            str(raw_catalog).strip() if raw_catalog is not None else None
        )
    connection.status = "untested"
    if "base_url" in values:
        connection.model_discovery_status = "untested"
        connection.model_discovery_message = None
    await db.flush()
    return connection


async def set_provider_credential(
    db: AsyncSession, connection: ProviderConnection, api_key: str
) -> ProviderConnection:
    if connection.is_read_only:
        raise ProviderCredentialError("provider_connection_read_only")
    value = api_key.strip()
    connection.credential_ciphertext = ProviderCredentialVault().seal(value)
    connection.api_key_hint = value[-4:]
    connection.credential_source = "database"
    connection.status = "untested"
    connection.last_test_message = None
    await db.flush()
    return connection


async def clear_provider_credential(
    db: AsyncSession, connection: ProviderConnection
) -> ProviderConnection:
    if connection.is_read_only:
        raise ProviderCredentialError("provider_connection_read_only")
    connection.credential_ciphertext = None
    connection.api_key_hint = None
    connection.credential_source = "none"
    connection.status = "untested"
    connection.last_test_message = "凭据已删除，请重新配置后检测连接。"
    await db.flush()
    return connection


def _test_headers(connection: ProviderConnection) -> dict[str, str]:
    runtime = resolve_connection_runtime(connection, connection.capabilities[0])
    key = next((str(value) for name, value in runtime.items() if name.endswith("_api_key")), "")
    return {"Authorization": f"Bearer {key}"} if key else {}


async def _provider_probe_runtime_settings(
    db: AsyncSession,
    connection: ProviderConnection,
    *,
    capability: str,
    model: str,
) -> dict[str, Any]:
    """Build a cost-only runtime snapshot for one untrusted live probe."""

    global_row = await db.scalar(select(AppSetting).where(AppSetting.key == "global"))
    persisted = dict(global_row.value or {}) if global_row is not None else {}
    runtime = {
        "max_daily_model_cost": max(
            0.0,
            float(persisted.get("max_daily_model_cost", settings.max_daily_model_cost) or 0),
        ),
        "llm_max_output_tokens": output_token_cap({}, "provider_probe"),
        "provider_probe_capability": capability,
        "provider_probe_fallback_price": {
            "request_price": _PROVIDER_PROBE_FALLBACK_REQUEST_PRICE_USD,
        },
        **resolve_connection_runtime(connection, capability),
    }
    model_key = "llm_model" if capability == "llm" else f"{capability}_model"
    runtime[model_key] = model.strip()

    # Approved prices win over the explicit conservative fallback.
    from app.services.model_price_service import attach_approved_quote

    await attach_approved_quote(
        db,
        runtime,
        connection_id=connection.id,
        model=model,
        capability=capability,
    )
    return runtime


def _provider_probe_usage(response: httpx.Response) -> tuple[int | None, int | None]:
    """Extract common usage fields; unknown dialects remain conservatively charged."""

    try:
        data = response.json()
    except (ValueError, TypeError):
        return None, None
    if not isinstance(data, dict):
        return None, None

    usage = data.get("usage")
    if isinstance(usage, dict):
        token_in = usage.get("prompt_tokens", usage.get("input_tokens"))
        token_out = usage.get("completion_tokens", usage.get("output_tokens", 0))
        if isinstance(token_in, int) and isinstance(token_out, int):
            return token_in, token_out

    token_in = data.get("prompt_eval_count")
    token_out = data.get("eval_count", 0)
    if isinstance(token_in, int) and isinstance(token_out, int):
        return token_in, token_out
    return None, None


def _probe_configuration_snapshot(connection: ProviderConnection) -> tuple[Any, ...]:
    """Identify every persisted input that can change a probe result."""
    return (
        str(connection.kind),
        str(connection.base_url or ""),
        tuple(str(value) for value in (connection.capabilities or [])),
        str(getattr(connection, "credential_source", None) or ""),
        str(getattr(connection, "credential_ciphertext", None) or ""),
        str(getattr(connection, "environment_key_name", None) or ""),
        str(getattr(connection, "configuration_fingerprint", None) or ""),
    )


def _probe_result_snapshot(connection: ProviderConnection) -> tuple[Any, ...]:
    """Detect a newer probe for the same configuration."""
    return (
        getattr(connection, "last_tested_at", None),
        str(getattr(connection, "status", None) or ""),
        str(getattr(connection, "last_test_message", None) or ""),
        tuple(str(value) for value in (getattr(connection, "available_models", None) or [])),
        tuple(str(value) for value in (getattr(connection, "discovered_models", None) or [])),
        tuple(str(value) for value in (getattr(connection, "verified_models", None) or [])),
        str(getattr(connection, "model_discovery_status", None) or ""),
        getattr(connection, "models_refreshed_at", None),
    )


def _provider_test_out(
    connection: ProviderConnection,
    *,
    checked_at: datetime,
    status: str | None = None,
    message: str | None = None,
) -> ProviderConnectionTestOut:
    has_discovery_fields = hasattr(connection, "discovered_models") and hasattr(
        connection, "verified_models"
    )
    discovered = list(getattr(connection, "discovered_models", None) or [])
    verified = list(getattr(connection, "verified_models", None) or [])
    if not has_discovery_fields:
        verified = list(getattr(connection, "available_models", None) or [])
    available = _merge_models(discovered, verified)
    if not available:
        available = list(getattr(connection, "available_models", None) or [])
    return ProviderConnectionTestOut(
        status=status or connection.status,
        message=message or connection.last_test_message or "连接状态未更新。",
        capabilities=list(connection.capabilities or []),
        available_models=available,
        discovered_models=discovered,
        verified_models=verified,
        model_discovery_status=getattr(connection, "model_discovery_status", "untested"),
        model_discovery_message=getattr(connection, "model_discovery_message", None),
        models_refreshed_at=getattr(connection, "models_refreshed_at", None),
        checked_at=checked_at,
    )


async def test_provider_connection(
    db: AsyncSession,
    connection: ProviderConnection,
    *,
    client: httpx.AsyncClient | None = None,
    request: ProviderConnectionTestRequest | None = None,
    gateway: ProviderGateway | None = None,
    session_factory: Callable[[], Any] | None = None,
) -> ProviderConnectionTestOut:
    checked_at = datetime.now(timezone.utc)
    models: list[str] = []
    status = "ready"
    message = "连接可用。"
    request = request or ProviderConnectionTestRequest()
    configuration_snapshot = _probe_configuration_snapshot(connection)
    result_snapshot = _probe_result_snapshot(connection)
    network_probe_performed = False
    discovery_status = str(getattr(connection, "model_discovery_status", "untested"))
    discovery_message = getattr(connection, "model_discovery_message", None)
    if request.mode == "metadata" and getattr(connection, "credential_source", "none") == "environment":
        discovery_status = "unsupported"
        discovery_message = "部署环境连接不支持供应商模型发现，仅展示配置模型。"
        status = connection.status
        message = connection.last_test_message or discovery_message
    elif connection.kind == "dev":
        models = ["dev-llm", "dev-embedding"]
        message = "演示连接可用，但不会调用真实模型。"
        discovery_status = "unsupported"
        discovery_message = "演示连接不支持供应商模型发现。"
    else:
        if not connection.base_url:
            status, message = "incompatible", "请填写 Provider 地址。"
            if request.mode == "metadata":
                discovery_status, discovery_message = "incompatible", message
        else:
            owns_client = client is None
            http_client = client or httpx.AsyncClient(timeout=10.0)
            try:
                probe = build_provider_probe(
                    kind=connection.kind,
                    mode=request.mode,
                    base_url=connection.base_url,
                    capability=request.capability,
                    model=request.model,
                    embedding_dim=request.embedding_dim,
                )
                governed_runtime: dict[str, Any] | None = None
                if (
                    request.mode == "live"
                    and probe.method == "POST"
                    and connection.kind in _EXTERNALLY_BILLED_PROBE_KINDS
                    and (isinstance(db, AsyncSession) or gateway is not None)
                ):
                    governed_runtime = await _provider_probe_runtime_settings(
                        db,
                        connection,
                        capability=str(request.capability),
                        model=str(request.model),
                    )
                # The route's connection lookup opens a read transaction. End
                # it before the network probe; only the result update below
                # belongs to the following write transaction.
                if isinstance(db, AsyncSession) and db.in_transaction():
                    await db.commit()
                # Block SSRF / credential exfiltration: only issue an HTTP request
                # (which carries the stored API key via _test_headers) after the
                # base_url has passed scheme + hostname validation. We do NOT
                # resolve DNS here because (a) DNS-rebinding can bypass it and
                # (b) tests mock http_client with placeholder hostnames. Operators
                # relying on strict DNS guarantees should front probes with an
                # egress proxy.
                try:
                    _validate_probe_base_url(connection.base_url)
                except ProviderProbeTargetError:
                    status, message = "incompatible", "Provider 地址不安全，已阻止检测。"
                    if request.mode == "metadata":
                        discovery_status, discovery_message = "incompatible", message
                    connection.status = status
                    connection.last_tested_at = checked_at
                    connection.last_test_message = message
                    if request.mode == "metadata":
                        connection.model_discovery_status = discovery_status
                        connection.model_discovery_message = discovery_message
                        connection.models_refreshed_at = checked_at
                    await db.flush()
                    return ProviderConnectionTestOut(
                        status=status,
                        message=message,
                        capabilities=list(connection.capabilities or []),
                        available_models=list(connection.available_models or []),
                        discovered_models=list(
                            getattr(connection, "discovered_models", None) or []
                        ),
                        verified_models=list(
                            getattr(connection, "verified_models", None) or []
                        ),
                        model_discovery_status=discovery_status,
                        model_discovery_message=discovery_message,
                        models_refreshed_at=getattr(
                            connection, "models_refreshed_at", None
                        ),
                        checked_at=checked_at,
                    )
                if probe.method == "POST":
                    network_probe_performed = True

                    async def operation() -> httpx.Response:
                        return await http_client.post(
                            probe.url or f"{connection.base_url.rstrip('/')}{probe.suffix}",
                            headers={
                                **_test_headers(connection),
                                "Content-Type": "application/json",
                            },
                            json=probe.payload,
                        )

                    if governed_runtime is None:
                        response = await operation()
                    else:
                        if session_factory is None:
                            from app.db import SessionLocal

                            session_factory = SessionLocal
                        call_context = ProviderCallContext.current(
                            purpose="provider_probe",
                        )
                        if call_context.user_id is None:
                            raise RuntimeError(
                                "provider_probe_user_attribution_required"
                            )
                        response = await (gateway or provider_gateway).invoke(
                            operation,
                            context=call_context,
                            runtime_settings=governed_runtime,
                            provider=runtime_provider_for_kind(
                                connection.kind, str(request.capability)
                            ),
                            model=str(request.model),
                            payload=probe.payload,
                            max_output_tokens=output_token_cap(
                                governed_runtime, "provider_probe"
                            ),
                            session_factory=session_factory,
                            result_usage=_provider_probe_usage,
                        )
                else:
                    network_probe_performed = True
                    response = await http_client.get(
                        f"{connection.base_url.rstrip('/')}{probe.suffix}",
                        headers=_test_headers(connection),
                    )
                if response.status_code in {401, 403}:
                    status, message = "auth_failed", "鉴权失败，请检查 API Key。"
                    if request.mode == "metadata":
                        discovery_status, discovery_message = "auth_failed", message
                elif response.status_code == 404 and request.mode == "metadata":
                    # 404 未校验任何凭证:此时放行为 ready 会让错误的 API Key 进入
                    # 生产路由(require_ready_provider_connection 仅看 status)。
                    # 保持 untested,引导用户做一次真实验证后再启用。
                    status, message = "untested", "连接可访问，但供应商不提供模型目录；请通过真实验证确认凭证后启用。"
                    discovery_status, discovery_message = "unsupported", "供应商不支持模型目录，请手动填写并真实验证。"
                else:
                    response.raise_for_status()
                    data = response.json()
                    if not isinstance(data, dict):
                        raise ValueError("provider_response_invalid")
                    outcome = parse_provider_probe(
                        kind=connection.kind,
                        mode=request.mode,
                        capability=request.capability,
                        model=request.model,
                        embedding_dim=request.embedding_dim,
                        data=data,
                        existing_models=list(connection.available_models or []),
                    )
                    status, message, models = outcome.status, outcome.message, outcome.models
                    if request.mode == "metadata":
                        discovery_status, discovery_message = "ready", outcome.message
            except httpx.TimeoutException:
                status, message = "timeout", "连接检测超时，请检查地址和网络。"
                if request.mode == "metadata":
                    discovery_status, discovery_message = "timeout", message
            except ModelPricingConfigurationError:
                raise
            except (AttributeError, TypeError, ValueError) as exc:
                if str(exc) == "provider_live_test_required":
                    status, message = "untested", "真实验证需要选择能力和模型。"
                elif str(exc) == "provider_embedding_dim_required":
                    status, message = "untested", "Ark 向量模型真实验证需要填写维度。"
                else:
                    status, message = "incompatible", "Provider 返回格式不兼容。"
                if request.mode == "metadata":
                    discovery_status, discovery_message = status, message
            except (httpx.RequestError, httpx.HTTPStatusError):
                status, message = "unreachable", "无法连接 Provider，请检查地址和服务状态。"
                if request.mode == "metadata":
                    discovery_status, discovery_message = "unreachable", message
            finally:
                if owns_client:
                    await http_client.aclose()
    if (
        request.mode == "metadata"
        and connection.status == "ready"
        and discovery_status in {"timeout", "unreachable", "incompatible"}
    ):
        status = "ready"
        message = connection.last_test_message or "连接状态保持可用，模型目录刷新失败。"
    if network_probe_performed and isinstance(db, AsyncSession):
        current = await db.get(
            ProviderConnection,
            connection.id,
            populate_existing=True,
            with_for_update=True,
        )
        if current is None or _probe_configuration_snapshot(current) != configuration_snapshot:
            if current is None:
                connection.status = "untested"
                connection.last_test_message = "连接配置在检测期间已删除。"
                return _provider_test_out(connection, checked_at=checked_at)
            return _provider_test_out(
                current,
                checked_at=checked_at,
                status="untested",
                message="连接配置在检测期间已更新，本次结果未保存，请重新检测。",
            )
        if _probe_result_snapshot(current) != result_snapshot:
            return _provider_test_out(
                current,
                checked_at=current.last_tested_at or checked_at,
                message=current.last_test_message or "已有更新的连接检测结果。",
            )
        connection = current
    connection.status = status
    connection.last_tested_at = checked_at
    connection.last_test_message = message
    if request.mode == "metadata":
        if discovery_status == "ready":
            connection.discovered_models = models
        connection.model_discovery_status = discovery_status
        connection.model_discovery_message = discovery_message
        connection.models_refreshed_at = checked_at
    elif status == "ready" and request.model:
        connection.verified_models = _merge_models(
            list(getattr(connection, "verified_models", None) or []), [request.model]
        )
    elif connection.kind == "dev":
        connection.verified_models = models
    connection.available_models = _merge_models(
        list(getattr(connection, "discovered_models", None) or []),
        list(getattr(connection, "verified_models", None) or []),
    )
    await db.flush()
    return _provider_test_out(connection, checked_at=checked_at, status=status, message=message)


async def delete_provider_connection(db: AsyncSession, connection: ProviderConnection) -> None:
    if connection.is_read_only:
        raise ProviderCredentialError("provider_connection_read_only")
    references: list[str] = []
    workspace_ref = await db.scalar(
        select(WorkspaceAiPolicy.id).where(
            or_(
                WorkspaceAiPolicy.primary_connection_id == connection.id,
                WorkspaceAiPolicy.fallback_connection_id == connection.id,
            )
        ).limit(1)
    )
    if workspace_ref:
        references.append("workspace_ai_policy")
    global_row = await db.scalar(select(AppSetting).where(AppSetting.key == "global"))
    if global_row:
        global_values = global_row.value or {}
        referenced_ids = {
            str(value)
            for key, value in global_values.items()
            if key.endswith("_connection_id") and value
        }
        for route_key in ("llm_fallback_routes", "rerank_fallback_routes"):
            for entry in global_values.get(route_key) or []:
                if isinstance(entry, dict) and entry.get("connection_id"):
                    referenced_ids.add(str(entry["connection_id"]))
        if str(connection.id) in referenced_ids:
            references.append("global_settings")
    if references:
        raise ProviderConnectionInUse(references)
    await db.delete(connection)
