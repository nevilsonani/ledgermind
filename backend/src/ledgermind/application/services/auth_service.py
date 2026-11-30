"""Authentication, tenant onboarding and API-key management."""

from __future__ import annotations

from dataclasses import dataclass

from ledgermind.core.clock import SYSTEM_CLOCK, Clock
from ledgermind.core.config import Settings
from ledgermind.core.errors import AuthenticationError, ConflictError, ValidationError
from ledgermind.core.ids import new_id
from ledgermind.core.logging import get_logger
from ledgermind.domain.identity.models import (
    ApiKey,
    Principal,
    Role,
    Scope,
    Tenant,
    User,
    validate_password_strength,
)
from ledgermind.infrastructure.crypto.passwords import (
    extract_prefix,
    generate_api_key,
    hash_password,
    verify_api_key,
    verify_password,
)
from ledgermind.infrastructure.crypto.tokens import TokenService
from ledgermind.infrastructure.db.unit_of_work import UnitOfWorkFactory

log = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class TokenPair:
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int = 1800


@dataclass(frozen=True, slots=True)
class MintedApiKey:
    id: str
    name: str
    prefix: str
    secret: str  # shown exactly once


class AuthService:
    def __init__(self, uow_factory: UnitOfWorkFactory, tokens: TokenService, settings: Settings,
                 *, clock: Clock = SYSTEM_CLOCK) -> None:
        self._uow = uow_factory
        self._tokens = tokens
        self._settings = settings
        self._clock = clock

    async def register_tenant(self, *, company_name: str, slug: str, email: str, password: str,
                              display_name: str = "", base_currency: str = "USD") -> tuple[Tenant, User]:
        validate_password_strength(password, minimum=self._settings.password_min_length)
        async with self._uow() as uow:
            if await uow.identity.get_tenant_by_slug(slug):
                raise ConflictError("that workspace slug is already taken", details={"slug": slug})
            if await uow.identity.get_user_by_email(email):
                raise ConflictError("a user with that email already exists")

            tenant = Tenant(id=new_id("ten"), name=company_name, slug=slug, base_currency=base_currency)
            owner = User(
                id=new_id("usr"), tenant_id=tenant.id, email=email,
                password_hash=hash_password(password, rounds=self._settings.bcrypt_rounds),
                display_name=display_name or email, role=Role.OWNER,
            )
            await uow.identity.create_tenant(tenant)
            await uow.identity.create_user(owner)
            await uow.audit.record(tenant_id=tenant.id, actor_id=owner.id, actor_kind="user",
                                   action="tenant.register", resource_type="tenant", resource_id=tenant.id,
                                   summary=f"Workspace {slug} created", detail={"slug": slug})
        log.info("tenant registered", extra={"tenant_id": tenant.id, "slug": slug})
        return tenant, owner

    async def login(self, *, email: str, password: str) -> TokenPair:
        now = self._clock.now()
        async with self._uow() as uow:
            user = await uow.identity.get_user_by_email(email)
            # Always run a verification so timing does not reveal account existence.
            valid = verify_password(password, user.password_hash if user else None)

            if user is None:
                raise AuthenticationError("invalid email or password")
            if user.is_locked(now):
                raise AuthenticationError("account temporarily locked after repeated failed logins",
                                          details={"locked_until": user.locked_until.isoformat()})
            if not user.is_active:
                raise AuthenticationError("account is disabled")
            if not valid:
                user.register_failed_login(now)
                await uow.identity.save_user(user)
                await uow.audit.record(tenant_id=user.tenant_id, actor_id=user.id, actor_kind="user",
                                       action="auth.login_failed", resource_type="user", resource_id=user.id)
                raise AuthenticationError("invalid email or password")

            user.register_successful_login(now)
            await uow.identity.save_user(user)
            pair = self._issue(user)
            await uow.audit.record(tenant_id=user.tenant_id, actor_id=user.id, actor_kind="user",
                                   action="auth.login", resource_type="user", resource_id=user.id)
        return pair

    async def refresh(self, refresh_token: str) -> TokenPair:
        claims = self._tokens.verify(refresh_token, expected_type="refresh")
        async with self._uow() as uow:
            user = await uow.identity.get_user(claims.subject)
            if user is None or not user.is_active:
                raise AuthenticationError("user no longer active")
            if user.token_version != claims.token_version:
                raise AuthenticationError("token has been revoked", details={"reason": "version_mismatch"})
            return self._issue(user)

    async def change_password(self, principal: Principal, *, current: str, new_password: str) -> None:
        validate_password_strength(new_password, minimum=self._settings.password_min_length)
        async with self._uow() as uow:
            user = await uow.identity.get_user(principal.id)
            if user is None or not verify_password(current, user.password_hash):
                raise AuthenticationError("current password is incorrect")
            user.password_hash = hash_password(new_password, rounds=self._settings.bcrypt_rounds)
            user.invalidate_tokens()  # log out everywhere
            user.password_changed_at = self._clock.now()
            await uow.identity.save_user(user)
            await uow.audit.record(tenant_id=user.tenant_id, actor_id=user.id, actor_kind="user",
                                   action="auth.password_change", resource_type="user", resource_id=user.id)

    async def invite_user(self, principal: Principal, *, email: str, password: str, role: Role,
                          display_name: str = "", approval_limit_minor: int | None = None) -> User:
        principal.require(Scope.USERS_MANAGE)
        if role.rank > principal.role.rank:
            raise ValidationError("cannot grant a role higher than your own")
        validate_password_strength(password, minimum=self._settings.password_min_length)
        async with self._uow() as uow:
            if await uow.identity.get_user_by_email(email):
                raise ConflictError("a user with that email already exists")
            user = User(id=new_id("usr"), tenant_id=principal.tenant_id, email=email,
                        password_hash=hash_password(password, rounds=self._settings.bcrypt_rounds),
                        display_name=display_name or email, role=role,
                        approval_limit_minor=approval_limit_minor)
            await uow.identity.create_user(user)
            await uow.audit.record(tenant_id=principal.tenant_id, actor_id=principal.id,
                                   actor_kind=principal.kind, action="user.invite",
                                   resource_type="user", resource_id=user.id,
                                   detail={"role": role.value})
        return user

    async def list_users(self, principal: Principal) -> list[User]:
        principal.require(Scope.ORG_READ)
        async with self._uow() as uow:
            return await uow.identity.list_users(principal.tenant_id)

    async def create_api_key(self, principal: Principal, *, name: str, role: Role = Role.VIEWER,
                             scopes: tuple[Scope, ...] = ()) -> MintedApiKey:
        principal.require(Scope.APIKEYS_MANAGE)
        if role.rank > principal.role.rank:
            raise ValidationError("cannot grant a key a role higher than your own")
        full, prefix, secret_hash = generate_api_key()
        key = ApiKey(id=new_id("key"), tenant_id=principal.tenant_id, created_by=principal.id,
                     name=name, prefix=prefix, secret_hash=secret_hash, role=role,
                     granted_scopes=frozenset(scopes))
        async with self._uow() as uow:
            await uow.identity.create_api_key(key)
            await uow.audit.record(tenant_id=principal.tenant_id, actor_id=principal.id,
                                   actor_kind=principal.kind, action="apikey.create",
                                   resource_type="api_key", resource_id=key.id,
                                   detail={"name": name, "role": role.value})
        return MintedApiKey(id=key.id, name=name, prefix=prefix, secret=full)

    async def revoke_api_key(self, principal: Principal, key_id: str) -> None:
        principal.require(Scope.APIKEYS_MANAGE)
        async with self._uow() as uow:
            if not await uow.identity.revoke_api_key(key_id, principal.tenant_id, self._clock.now()):
                raise ConflictError("api key not found or already revoked")
            await uow.audit.record(tenant_id=principal.tenant_id, actor_id=principal.id,
                                   actor_kind=principal.kind, action="apikey.revoke",
                                   resource_type="api_key", resource_id=key_id)

    async def list_api_keys(self, principal: Principal) -> list[ApiKey]:
        principal.require(Scope.APIKEYS_MANAGE)
        async with self._uow() as uow:
            return await uow.identity.list_api_keys(principal.tenant_id)

    # -- principal resolution (middleware) ------------------------------- #
    async def principal_from_access_token(self, token: str) -> Principal:
        claims = self._tokens.verify(token, expected_type="access")
        async with self._uow() as uow:
            user = await uow.identity.get_user(claims.subject)
            if user is None or not user.is_active or user.tenant_id != claims.tenant_id:
                raise AuthenticationError("user no longer valid")
            if user.token_version != claims.token_version:
                raise AuthenticationError("token has been revoked")
            return user.to_principal()

    async def principal_from_api_key(self, full_secret: str) -> Principal:
        prefix = extract_prefix(full_secret)
        if not prefix:
            raise AuthenticationError("malformed API key")
        now = self._clock.now()
        async with self._uow() as uow:
            key = await uow.identity.get_api_key_by_prefix(prefix)
            if key is None or not key.usable_at(now) or not verify_api_key(full_secret, key.secret_hash):
                raise AuthenticationError("invalid or expired API key")
            await uow.identity.touch_api_key(key.id, now)
            return key.to_principal()

    def _issue(self, user: User) -> TokenPair:
        access, _ = self._tokens.issue_access(subject=user.id, tenant_id=user.tenant_id,
                                              role=user.role.value, token_version=user.token_version)
        refresh, _ = self._tokens.issue_refresh(subject=user.id, tenant_id=user.tenant_id,
                                                role=user.role.value, token_version=user.token_version)
        return TokenPair(access_token=access, refresh_token=refresh,
                         expires_in=self._settings.access_token_ttl_seconds)
