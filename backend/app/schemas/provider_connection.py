import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

from app.providers.dialect import ProviderCapability, ProviderKind, ProviderStatus

ModelDiscoveryStatus = Literal[
    "untested", "ready", "unsupported", "auth_failed", "unreachable", "incompatible", "timeout"
]


class ProviderConnectionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=2, max_length=128)
    kind: ProviderKind
    base_url: str = Field(default="", max_length=500)
    capabilities: list[ProviderCapability] = Field(min_length=1)
    catalog_provider_id: str | None = Field(default=None, max_length=128)
    api_key: SecretStr | None = None

    @field_validator("name", "base_url")
    @classmethod
    def strip_text(cls, value: str) -> str:
        return value.strip()


class ProviderConnectionUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, min_length=2, max_length=128)
    base_url: str | None = Field(default=None, max_length=500)
    capabilities: list[ProviderCapability] | None = Field(default=None, min_length=1)
    catalog_provider_id: str | None = Field(default=None, max_length=128)


class ProviderCredentialUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    api_key: SecretStr


class ProviderConnectionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    name: str
    kind: ProviderKind
    base_url: str
    capabilities: list[ProviderCapability]
    status: ProviderStatus
    api_key_configured: bool
    api_key_hint: str | None
    credential_source: Literal["none", "database", "environment"]
    available_models: list[str]
    discovered_models: list[str]
    verified_models: list[str]
    model_discovery_status: ModelDiscoveryStatus
    model_discovery_message: str | None
    models_refreshed_at: datetime | None
    catalog_provider_id: str | None
    environment_synced: bool
    last_tested_at: datetime | None
    last_test_message: str | None
    is_read_only: bool
    created_at: datetime
    updated_at: datetime
    # 审计追溯用：连接创建者。连接本身是平台共享配置，任何 admin 均可管理。
    created_by_id: uuid.UUID | None = None


class ProviderConnectionTestOut(BaseModel):
    status: ProviderStatus
    message: str
    capabilities: list[ProviderCapability]
    available_models: list[str]
    discovered_models: list[str]
    verified_models: list[str]
    model_discovery_status: ModelDiscoveryStatus
    model_discovery_message: str | None
    models_refreshed_at: datetime | None
    checked_at: datetime


class ProviderConnectionTestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["metadata", "live"] = "metadata"
    capability: ProviderCapability | None = None
    model: str | None = Field(default=None, max_length=256)
    embedding_dim: int | None = Field(default=None, ge=1, le=65536)
