"""JWT access / refresh tokens.

Refresh tokens carry a ``token_version`` claim checked against the user record,
so a password change or an explicit "log out everywhere" invalidates every
outstanding session at once without a server-side session store.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

import jwt

from ledgermind.core.config import Settings
from ledgermind.core.errors import AuthenticationError
from ledgermind.core.ids import new_id


@dataclass(frozen=True, slots=True)
class TokenClaims:
    subject: str
    tenant_id: str
    role: str
    token_type: Literal["access", "refresh"]
    token_version: int
    expires_at: datetime
    jti: str


class TokenService:
    def __init__(self, settings: Settings) -> None:
        self._secret = settings.secret_key
        self._alg = settings.jwt_algorithm
        self._issuer = settings.jwt_issuer
        self._access_ttl = settings.access_token_ttl_seconds
        self._refresh_ttl = settings.refresh_token_ttl_seconds

    def _issue(self, *, subject, tenant_id, role, token_type, token_version, ttl) -> tuple[str, datetime]:
        now = datetime.now(UTC)
        expires = now + timedelta(seconds=ttl)
        payload = {
            "sub": subject, "tid": tenant_id, "role": role, "type": token_type,
            "tv": token_version, "iss": self._issuer,
            "iat": int(now.timestamp()), "nbf": int(now.timestamp()),
            "exp": int(expires.timestamp()), "jti": new_id("jti"),
        }
        return jwt.encode(payload, self._secret, algorithm=self._alg), expires

    def issue_access(self, *, subject, tenant_id, role, token_version) -> tuple[str, datetime]:
        return self._issue(subject=subject, tenant_id=tenant_id, role=role,
                           token_type="access", token_version=token_version, ttl=self._access_ttl)

    def issue_refresh(self, *, subject, tenant_id, role, token_version) -> tuple[str, datetime]:
        return self._issue(subject=subject, tenant_id=tenant_id, role=role,
                           token_type="refresh", token_version=token_version, ttl=self._refresh_ttl)

    def verify(self, token: str, *, expected_type: Literal["access", "refresh"]) -> TokenClaims:
        try:
            payload = jwt.decode(token, self._secret, algorithms=[self._alg], issuer=self._issuer,
                                 options={"require": ["exp", "sub", "type", "iss"]})
        except jwt.ExpiredSignatureError as exc:
            raise AuthenticationError("token has expired", details={"reason": "expired"}) from exc
        except jwt.InvalidTokenError as exc:
            raise AuthenticationError("invalid authentication token", details={"reason": "invalid"}) from exc
        if payload.get("type") != expected_type:
            raise AuthenticationError(f"expected a {expected_type} token", details={"got": payload.get("type")})
        return TokenClaims(
            subject=payload["sub"], tenant_id=payload["tid"], role=payload["role"],
            token_type=payload["type"], token_version=int(payload.get("tv", 1)),
            expires_at=datetime.fromtimestamp(payload["exp"], tz=UTC), jti=payload.get("jti", ""),
        )
