"""Identity, roles, scopes and segregation of duties.

Authorisation is scope-based; roles are named bundles of scopes. In an AP system
two separations are load-bearing and encoded here:

* **who may move money** (`payments:execute`, `invoices:approve`) is distinct
  from who may enter data (`invoices:write`) and who may configure policy
  (`policy:write`);
* **segregation of duties** -- the person who created or coded an invoice must
  not be the person who approves it. That rule lives in the approvals domain,
  but the roles here make it expressible.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from ledgermind.core.errors import PermissionDeniedError, TenantIsolationError, ValidationError

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")


class Role(StrEnum):
    OWNER = "owner"
    ADMIN = "admin"
    CONTROLLER = "controller"          # senior finance; high approval limits, policy
    AP_MANAGER = "ap_manager"          # runs AP, approves within limit, pays
    AP_CLERK = "ap_clerk"              # enters/codes invoices, cannot approve own
    APPROVER = "approver"              # department budget owner; approves their spend
    AUDITOR = "auditor"                # read-only incl. audit log and evidence
    VIEWER = "viewer"

    @property
    def rank(self) -> int:
        return {
            "owner": 7, "admin": 6, "controller": 5, "ap_manager": 4,
            "approver": 3, "ap_clerk": 2, "auditor": 2, "viewer": 1,
        }[self.value]


class Scope(StrEnum):
    ORG_READ = "org:read"
    ORG_WRITE = "org:write"
    USERS_MANAGE = "users:manage"
    APIKEYS_MANAGE = "apikeys:manage"

    VENDORS_READ = "vendors:read"
    VENDORS_WRITE = "vendors:write"
    VENDORS_BANK_READ = "vendors:bank_read"      # view decrypted bank details (audited)

    PO_READ = "po:read"
    PO_WRITE = "po:write"

    INVOICES_READ = "invoices:read"
    INVOICES_WRITE = "invoices:write"
    INVOICES_CODE = "invoices:code"              # assign GL coding
    INVOICES_APPROVE = "invoices:approve"        # approve for payment
    INVOICES_OVERRIDE = "invoices:override"      # override a match/policy exception

    PAYMENTS_READ = "payments:read"
    PAYMENTS_EXECUTE = "payments:execute"        # schedule/run payments

    POLICY_READ = "policy:read"
    POLICY_WRITE = "policy:write"

    AGENT_USE = "agent:use"                      # use the NL copilot
    AGENT_ACT = "agent:act"                      # let the agent take write actions

    INTEGRATIONS_READ = "integrations:read"
    INTEGRATIONS_MANAGE = "integrations:manage"

    AUDIT_READ = "audit:read"
    ANALYTICS_READ = "analytics:read"


_VIEWER: frozenset[Scope] = frozenset({
    Scope.ORG_READ, Scope.VENDORS_READ, Scope.PO_READ, Scope.INVOICES_READ,
    Scope.PAYMENTS_READ, Scope.POLICY_READ, Scope.ANALYTICS_READ,
})
_AUDITOR: frozenset[Scope] = _VIEWER | {Scope.AUDIT_READ, Scope.VENDORS_BANK_READ, Scope.INTEGRATIONS_READ}
_AP_CLERK: frozenset[Scope] = _VIEWER | {
    Scope.VENDORS_WRITE, Scope.PO_READ, Scope.INVOICES_WRITE, Scope.INVOICES_CODE,
    Scope.AGENT_USE,
}
_APPROVER: frozenset[Scope] = _VIEWER | {Scope.INVOICES_APPROVE, Scope.AGENT_USE}
_AP_MANAGER: frozenset[Scope] = _AP_CLERK | _APPROVER | {
    Scope.PO_WRITE, Scope.PAYMENTS_READ, Scope.PAYMENTS_EXECUTE, Scope.INVOICES_OVERRIDE,
    Scope.VENDORS_BANK_READ, Scope.INTEGRATIONS_READ, Scope.AGENT_ACT, Scope.AUDIT_READ,
}
_CONTROLLER: frozenset[Scope] = _AP_MANAGER | {Scope.POLICY_WRITE, Scope.INTEGRATIONS_MANAGE}
_ADMIN: frozenset[Scope] = _CONTROLLER | {Scope.ORG_WRITE, Scope.USERS_MANAGE, Scope.APIKEYS_MANAGE}
_OWNER: frozenset[Scope] = _ADMIN

ROLE_SCOPES: dict[Role, frozenset[Scope]] = {
    Role.VIEWER: _VIEWER,
    Role.AUDITOR: _AUDITOR,
    Role.AP_CLERK: _AP_CLERK,
    Role.APPROVER: _APPROVER,
    Role.AP_MANAGER: _AP_MANAGER,
    Role.CONTROLLER: _CONTROLLER,
    Role.ADMIN: _ADMIN,
    Role.OWNER: _OWNER,
}


def scopes_for(role: Role) -> frozenset[Scope]:
    return ROLE_SCOPES[role]


@dataclass(frozen=True, slots=True)
class Principal:
    id: str
    tenant_id: str
    kind: str  # user | api_key | agent | worker | system | integration
    role: Role
    email: str | None = None
    display_name: str = ""
    granted_scopes: frozenset[Scope] = field(default_factory=frozenset)
    api_key_id: str | None = None
    # The maximum invoice amount (minor units) this principal may approve. Set
    # from role/config; the approval domain enforces it.
    approval_limit_minor: int | None = None
    is_service: bool = False

    @property
    def effective_scopes(self) -> frozenset[Scope]:
        role_scopes = scopes_for(self.role)
        return role_scopes & self.granted_scopes if self.granted_scopes else role_scopes

    def has(self, scope: Scope) -> bool:
        return scope in self.effective_scopes

    def require(self, *scopes: Scope) -> None:
        missing = [s for s in scopes if not self.has(s)]
        if missing:
            raise PermissionDeniedError("missing required permission", details={
                "required": [str(s) for s in missing], "role": str(self.role),
            })

    def require_same_tenant(self, tenant_id: str) -> None:
        if self.tenant_id != tenant_id:
            raise TenantIsolationError("resource belongs to a different tenant", details={
                "principal_tenant": self.tenant_id, "resource_tenant": tenant_id,
            })

    @classmethod
    def system(cls, tenant_id: str = "system") -> Principal:
        return cls(id="system", tenant_id=tenant_id, kind="system", role=Role.OWNER,
                   display_name="ledgermind-system", is_service=True)

    @classmethod
    def agent(cls, tenant_id: str, on_behalf_of: str, role: Role, scopes: frozenset[Scope], limit_minor: int | None) -> Principal:
        """An agent principal acts *within* the delegating user's authority."""
        return cls(id=f"agent:{on_behalf_of}", tenant_id=tenant_id, kind="agent", role=role,
                   display_name="copilot-agent", granted_scopes=scopes, approval_limit_minor=limit_minor,
                   is_service=True)


@dataclass(slots=True)
class Tenant:
    id: str
    name: str
    slug: str
    base_currency: str = "USD"
    is_active: bool = True
    auto_approve_ceiling_minor: int = 100_000  # $1,000.00 default
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValidationError("tenant name is required")
        if not re.fullmatch(r"[a-z0-9][a-z0-9\-]{1,48}", self.slug or ""):
            raise ValidationError("slug must be lowercase alphanumeric with hyphens, 2-49 chars")


@dataclass(slots=True)
class User:
    id: str
    tenant_id: str
    email: str
    password_hash: str
    display_name: str = ""
    role: Role = Role.VIEWER
    approval_limit_minor: int | None = None
    is_active: bool = True
    failed_logins: int = 0
    locked_until: datetime | None = None
    last_login_at: datetime | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    password_changed_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    token_version: int = 1

    def __post_init__(self) -> None:
        self.email = (self.email or "").strip().lower()
        if not _EMAIL.match(self.email):
            raise ValidationError("a valid email address is required")

    def to_principal(self) -> Principal:
        return Principal(id=self.id, tenant_id=self.tenant_id, kind="user", role=self.role,
                         email=self.email, display_name=self.display_name or self.email,
                         approval_limit_minor=self.approval_limit_minor)

    def is_locked(self, now: datetime) -> bool:
        return self.locked_until is not None and self.locked_until > now

    def register_failed_login(self, now: datetime, *, threshold: int = 5, lock_minutes: int = 15) -> None:
        self.failed_logins += 1
        if self.failed_logins >= threshold:
            over = self.failed_logins - threshold
            self.locked_until = now + timedelta(minutes=min(lock_minutes * (2**over), 24 * 60))

    def register_successful_login(self, now: datetime) -> None:
        self.failed_logins = 0
        self.locked_until = None
        self.last_login_at = now

    def invalidate_tokens(self) -> None:
        self.token_version += 1


@dataclass(slots=True)
class ApiKey:
    id: str
    tenant_id: str
    created_by: str
    name: str
    prefix: str
    secret_hash: str
    role: Role = Role.VIEWER
    granted_scopes: frozenset[Scope] = field(default_factory=frozenset)
    expires_at: datetime | None = None
    last_used_at: datetime | None = None
    revoked_at: datetime | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    def usable_at(self, now: datetime) -> bool:
        if self.revoked_at is not None:
            return False
        return self.expires_at is None or self.expires_at > now

    def to_principal(self) -> Principal:
        return Principal(id=self.created_by, tenant_id=self.tenant_id, kind="api_key", role=self.role,
                         display_name=f"api-key:{self.name}", granted_scopes=frozenset(self.granted_scopes),
                         api_key_id=self.id, is_service=True)


def validate_password_strength(password: str, *, minimum: int = 12) -> None:
    if len(password or "") < minimum:
        raise ValidationError(f"password must be at least {minimum} characters")
    if len(password) > 256:
        raise ValidationError("password must be at most 256 characters")
    lowered = password.lower()
    for banned in ("password", "ledgermind", "123456", "qwerty", "letmein", "admin123", "welcome"):
        if banned in lowered:
            raise ValidationError("password contains a commonly used phrase")
    if len(set(password)) < 5:
        raise ValidationError("password is too repetitive")
