"""Identity DTOs: registration, login, users, API keys."""

from __future__ import annotations

from datetime import datetime

from pydantic import EmailStr, Field

from ledgermind.api.schemas.common import Schema
from ledgermind.application.services.auth_service import MintedApiKey
from ledgermind.domain.identity.models import ApiKey, Principal, Role, Scope, User


class RegisterRequest(Schema):
    company_name: str = Field(min_length=2, max_length=120)
    slug: str = Field(min_length=2, max_length=60, pattern=r"^[a-z0-9][a-z0-9-]{1,58}[a-z0-9]$")
    email: EmailStr
    password: str = Field(min_length=12, max_length=256)
    display_name: str = Field(default="", max_length=120)
    base_currency: str = Field(default="USD", pattern=r"^[A-Z]{3}$")


class LoginRequest(Schema):
    email: EmailStr
    password: str = Field(min_length=1, max_length=256)


class RefreshRequest(Schema):
    refresh_token: str = Field(min_length=10)


class ChangePasswordRequest(Schema):
    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=12, max_length=256)


class TokenResponse(Schema):
    access_token: str
    refresh_token: str
    token_type: str = "Bearer"
    expires_in: int = Field(description="Access-token lifetime in seconds.")


class UserOut(Schema):
    id: str
    tenant_id: str
    email: str
    display_name: str
    role: Role
    is_active: bool
    approval_limit: int | None = Field(
        default=None, description="Personal approval ceiling in minor units; null means the role default.")
    last_login_at: datetime | None = None
    created_at: datetime

    @classmethod
    def of(cls, user: User) -> "UserOut":
        return cls(id=user.id, tenant_id=user.tenant_id, email=user.email,
                   display_name=user.display_name, role=user.role, is_active=user.is_active,
                   approval_limit=user.approval_limit_minor,
                   last_login_at=user.last_login_at, created_at=user.created_at)


class InviteUserRequest(Schema):
    email: EmailStr
    password: str = Field(min_length=12, max_length=256)
    role: Role
    display_name: str = Field(default="", max_length=120)
    approval_limit_minor: int | None = Field(default=None, ge=0)


class WhoAmI(Schema):
    id: str
    tenant_id: str
    kind: str
    role: Role
    email: str | None
    display_name: str
    scopes: list[str]
    approval_limit_minor: int | None
    api_key_id: str | None = None
    is_service: bool = False

    @classmethod
    def of(cls, principal: Principal) -> "WhoAmI":
        return cls(id=principal.id, tenant_id=principal.tenant_id, kind=principal.kind,
                   role=principal.role, email=principal.email,
                   display_name=principal.display_name,
                   scopes=sorted(s.value for s in principal.effective_scopes),
                   approval_limit_minor=principal.approval_limit_minor,
                   api_key_id=principal.api_key_id, is_service=principal.is_service)


class CreateApiKeyRequest(Schema):
    name: str = Field(min_length=2, max_length=80)
    role: Role = Role.VIEWER
    scopes: list[Scope] = Field(
        default_factory=list,
        description="Optional narrowing: if given, the key gets only these scopes "
                    "(never more than its role allows). Empty means the role's defaults.")


class ApiKeyOut(Schema):
    id: str
    name: str
    prefix: str
    role: Role
    granted_scopes: list[str]
    expires_at: datetime | None
    last_used_at: datetime | None
    revoked_at: datetime | None
    created_at: datetime

    @classmethod
    def of(cls, key: ApiKey) -> "ApiKeyOut":
        return cls(id=key.id, name=key.name, prefix=key.prefix, role=key.role,
                   granted_scopes=sorted(s.value for s in key.granted_scopes),
                   expires_at=key.expires_at, last_used_at=key.last_used_at,
                   revoked_at=key.revoked_at, created_at=key.created_at)


class MintedApiKeyOut(Schema):
    id: str
    name: str
    prefix: str
    secret: str = Field(description="Shown exactly once. Store it now; it is not recoverable.")

    @classmethod
    def of(cls, minted: MintedApiKey) -> "MintedApiKeyOut":
        return cls(id=minted.id, name=minted.name, prefix=minted.prefix, secret=minted.secret)
