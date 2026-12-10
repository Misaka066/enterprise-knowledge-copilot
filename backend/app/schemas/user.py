import uuid

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator
from pydantic_core import PydanticCustomError

from app.security import PasswordPolicyError, validate_new_password


class PasswordPayload(BaseModel):
    password: str

    @field_validator("password")
    @classmethod
    def validate_password(cls, value: str) -> str:
        try:
            return validate_new_password(value)
        except PasswordPolicyError as exc:
            raise PydanticCustomError("password_policy_violation", str(exc)) from exc


class UserCreate(PasswordPayload):
    email: EmailStr
    display_name: str = ""
    role: str = "user"
    is_demo: bool = False


class UserUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    display_name: str | None = None
    role: str | None = None
    is_active: bool | None = None


class UserBudgetOverride(BaseModel):
    """None restores the default; zero deliberately pauses model calls."""

    daily_budget_override: float | None = Field(default=None, ge=0)


class PasswordReset(PasswordPayload):
    pass


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    email: EmailStr
    display_name: str
    role: str
    is_active: bool
    is_demo: bool = False
    daily_budget_override: float | None = None

    @field_validator("is_demo", mode="before")
    @classmethod
    def normalize_pending_demo_default(cls, value: object) -> bool:
        # SQLAlchemy column defaults are applied on flush, so a just-created
        # in-memory User can temporarily expose None at this response boundary.
        return False if value is None else bool(value)
