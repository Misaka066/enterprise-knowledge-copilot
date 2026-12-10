from datetime import datetime

from pydantic import BaseModel, ConfigDict


class UserPreferencesOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    always_show_handling: bool = False
    expires_at: datetime | None = None


class UserPreferencesUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    always_show_handling: bool
