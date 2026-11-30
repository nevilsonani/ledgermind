"""Ledgermind error hierarchy.

Every expected failure carries a stable machine ``code`` and an HTTP
``status_code`` so the API returns a predictable envelope and the frontend can
branch on behaviour. The domain decides whether a condition is a client error,
a conflict, or an upstream failure -- the API layer should not re-derive that.
"""

from __future__ import annotations

from typing import Any


class LedgermindError(Exception):
    code = "internal_error"
    status_code = 500
    retryable = False

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "details": self.details}


# -- client / validation ---------------------------------------------------- #
class ValidationError(LedgermindError):
    code = "validation_error"
    status_code = 422


class NotFoundError(LedgermindError):
    code = "not_found"
    status_code = 404


class ConflictError(LedgermindError):
    code = "conflict"
    status_code = 409


class DuplicateError(ConflictError):
    code = "duplicate"


class PreconditionFailedError(LedgermindError):
    code = "precondition_failed"
    status_code = 412


# -- identity / authorisation ----------------------------------------------- #
class AuthenticationError(LedgermindError):
    code = "unauthenticated"
    status_code = 401


class PermissionDeniedError(LedgermindError):
    code = "permission_denied"
    status_code = 403


class TenantIsolationError(PermissionDeniedError):
    """A request that would cross a tenant boundary -- always a bug or attack."""

    code = "tenant_isolation_violation"


class SegregationOfDutiesError(PermissionDeniedError):
    """The same principal cannot both create and approve the same item."""

    code = "segregation_of_duties"


class ApprovalRequiredError(PermissionDeniedError):
    """A sensitive action needs human approval before it can proceed."""

    code = "approval_required"
    status_code = 403


# -- domain / workflow ------------------------------------------------------ #
class IllegalStateTransitionError(ConflictError):
    code = "illegal_state_transition"


class PolicyViolationError(LedgermindError):
    code = "policy_violation"
    status_code = 422


class MatchExceptionError(LedgermindError):
    code = "match_exception"
    status_code = 422


class BudgetExceededError(LedgermindError):
    code = "budget_exceeded"
    status_code = 422


class OptimisticConcurrencyError(ConflictError):
    code = "optimistic_concurrency"


# -- rate / quota ----------------------------------------------------------- #
class RateLimitedError(LedgermindError):
    code = "rate_limited"
    status_code = 429
    retryable = True

    def __init__(self, message: str, *, retry_after: float = 1.0, details=None) -> None:
        super().__init__(message, details=details)
        self.retry_after = retry_after


# -- AI provider ------------------------------------------------------------ #
class AIProviderError(LedgermindError):
    code = "ai_provider_error"
    status_code = 502
    retryable = True


class AITimeoutError(AIProviderError):
    code = "ai_timeout"
    status_code = 504


class AIRateLimitedError(AIProviderError):
    code = "ai_rate_limited"
    status_code = 429

    def __init__(self, message: str, *, retry_after: float = 2.0, details=None) -> None:
        super().__init__(message, details=details)
        self.retry_after = retry_after


class MalformedAIOutputError(AIProviderError):
    code = "malformed_ai_output"


class LowConfidenceError(LedgermindError):
    """An AI extraction/decision was too uncertain to act on autonomously."""

    code = "low_confidence"
    status_code = 422


# -- integrations ----------------------------------------------------------- #
class IntegrationError(LedgermindError):
    code = "integration_error"
    status_code = 502
    retryable = True


class IntegrationAuthError(IntegrationError):
    code = "integration_auth_error"
    retryable = False


class WebhookSignatureError(LedgermindError):
    code = "invalid_webhook_signature"
    status_code = 401


class TokenExpiredError(IntegrationError):
    code = "integration_token_expired"
    retryable = False


class CircuitOpenError(LedgermindError):
    code = "circuit_open"
    status_code = 503
    retryable = True

    def __init__(self, message: str, *, retry_after: float = 5.0, details=None) -> None:
        super().__init__(message, details=details)
        self.retry_after = retry_after


# -- persistence / jobs ----------------------------------------------------- #
class StorageError(LedgermindError):
    code = "storage_error"
    retryable = True


class JobLeaseLostError(LedgermindError):
    code = "job_lease_lost"
    retryable = True


class DataIntegrityError(LedgermindError):
    code = "data_integrity_error"
