"""Authentication, team management and API keys."""

from __future__ import annotations

from fastapi import APIRouter, Depends, status

from ledgermind.api.dependencies import ContainerDep, PrincipalDep, requires
from ledgermind.api.schemas.auth import (
    ApiKeyOut,
    ChangePasswordRequest,
    CreateApiKeyRequest,
    InviteUserRequest,
    LoginRequest,
    MintedApiKeyOut,
    RefreshRequest,
    RegisterRequest,
    TokenResponse,
    UserOut,
    WhoAmI,
)
from ledgermind.api.schemas.common import Acknowledged
from ledgermind.domain.identity.models import Principal, Scope

router = APIRouter(prefix="/auth", tags=["auth"])


def _tokens(pair) -> TokenResponse:
    return TokenResponse(access_token=pair.access_token, refresh_token=pair.refresh_token,
                         token_type="Bearer", expires_in=pair.expires_in)


@router.post("/register", response_model=TokenResponse, status_code=status.HTTP_201_CREATED,
             summary="Create a workspace and its owner")
async def register(body: RegisterRequest, container: ContainerDep) -> TokenResponse:
    await container.auth_service.register_tenant(
        company_name=body.company_name, slug=body.slug, email=body.email,
        password=body.password, display_name=body.display_name,
        base_currency=body.base_currency,
    )
    # Logging in rather than minting inline keeps one code path for issuing
    # tokens, including the failed-login counters and last_login bookkeeping.
    return _tokens(await container.auth_service.login(email=body.email, password=body.password))


@router.post("/login", response_model=TokenResponse, summary="Exchange credentials for tokens")
async def login(body: LoginRequest, container: ContainerDep) -> TokenResponse:
    return _tokens(await container.auth_service.login(email=body.email, password=body.password))


@router.post("/refresh", response_model=TokenResponse, summary="Rotate an access token")
async def refresh(body: RefreshRequest, container: ContainerDep) -> TokenResponse:
    return _tokens(await container.auth_service.refresh(body.refresh_token))


@router.get("/me", response_model=WhoAmI, summary="The caller's identity and effective scopes")
async def me(principal: PrincipalDep) -> WhoAmI:
    return WhoAmI.of(principal)


@router.post("/password", response_model=Acknowledged, summary="Change your own password")
async def change_password(body: ChangePasswordRequest, principal: PrincipalDep,
                          container: ContainerDep) -> Acknowledged:
    await container.auth_service.change_password(
        principal, current=body.current_password, new_password=body.new_password)
    # Changing a password bumps the user's token version, which invalidates
    # every previously issued token -- including on other devices.
    return Acknowledged(message="password changed; existing sessions were revoked")


@router.get("/users", response_model=list[UserOut], summary="List workspace members")
async def list_users(container: ContainerDep,
                     principal: Principal = Depends(requires(Scope.ORG_READ))) -> list[UserOut]:
    return [UserOut.of(u) for u in await container.auth_service.list_users(principal)]


@router.post("/users", response_model=UserOut, status_code=status.HTTP_201_CREATED,
             summary="Add a member")
async def invite_user(body: InviteUserRequest, container: ContainerDep,
                      principal: Principal = Depends(requires(Scope.USERS_MANAGE))) -> UserOut:
    user = await container.auth_service.invite_user(
        principal, email=body.email, password=body.password, role=body.role,
        display_name=body.display_name, approval_limit_minor=body.approval_limit_minor)
    return UserOut.of(user)


@router.get("/api-keys", response_model=list[ApiKeyOut], summary="List API keys")
async def list_api_keys(container: ContainerDep,
                        principal: Principal = Depends(requires(Scope.APIKEYS_MANAGE))) -> list[ApiKeyOut]:
    return [ApiKeyOut.of(k) for k in await container.auth_service.list_api_keys(principal)]


@router.post("/api-keys", response_model=MintedApiKeyOut, status_code=status.HTTP_201_CREATED,
             summary="Mint an API key (secret shown once)")
async def create_api_key(body: CreateApiKeyRequest, container: ContainerDep,
                         principal: Principal = Depends(requires(Scope.APIKEYS_MANAGE))) -> MintedApiKeyOut:
    minted = await container.auth_service.create_api_key(
        principal, name=body.name, role=body.role, scopes=tuple(body.scopes))
    return MintedApiKeyOut.of(minted)


@router.delete("/api-keys/{key_id}", response_model=Acknowledged, summary="Revoke an API key")
async def revoke_api_key(key_id: str, container: ContainerDep,
                         principal: Principal = Depends(requires(Scope.APIKEYS_MANAGE))) -> Acknowledged:
    await container.auth_service.revoke_api_key(principal, key_id)
    return Acknowledged(message="key revoked")
