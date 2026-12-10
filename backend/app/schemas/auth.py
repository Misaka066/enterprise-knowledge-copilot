import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, EmailStr, field_validator


class Token(BaseModel):
    # Kept for CLI/backwards compatibility; the browser uses the HttpOnly
    # cookie set by /auth/login and never persists this value.
    access_token: str = ""
    token_type: str = "bearer"
    csrf_token: str | None = None


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    email: EmailStr
    display_name: str
    role: str
    is_active: bool
    is_demo: bool = False
    demo_session_expires_at: datetime | None = None

    @field_validator("is_demo", mode="before")
    @classmethod
    def normalize_pending_demo_default(cls, value: object) -> bool:
        return False if value is None else bool(value)


class UserBudgetOut(BaseModel):
    budget_date: str
    limit: float
    spent: float
    reserved: float
    carry_in_debt: float
    remaining: float
    ratio: float
    state: str
    reset_at: datetime
