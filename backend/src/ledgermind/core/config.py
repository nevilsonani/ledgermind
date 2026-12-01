"""Typed application configuration.

Nothing secret has a usable default: :meth:`Settings.validate_for_runtime`
refuses to boot a production environment with placeholder keys. Every knob that
affects money movement or autonomy (auto-approval ceiling, match tolerances,
AI-confidence floor) is configuration, not a buried constant, so finance can
tune the platform's risk appetite without a code change.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Annotated, Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

Environment = Literal["development", "test", "staging", "production"]
DEV_PLACEHOLDER = "dev-only-insecure-change-me"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(".env", "../.env"),
        env_file_encoding="utf-8",
        env_prefix="LEDGERMIND_",
        extra="ignore",
        case_sensitive=False,
    )

    # -- runtime ----------------------------------------------------------- #
    environment: Environment = "development"
    service_name: str = "ledgermind-api"
    log_level: str = "INFO"
    log_format: Literal["json", "console"] = "json"
    debug_errors: bool = False

    # -- http -------------------------------------------------------------- #
    host: str = "127.0.0.1"
    port: int = 8000
    root_path: str = ""
    # NoDecode, because pydantic-settings JSON-decodes list-typed fields at the
    # *source* level -- before any validator runs. Without it a plain
    # comma-separated value, which is what every deployment actually writes,
    # raises SettingsError at startup and the service never boots. The
    # _split_csv validator below then accepts CSV or a JSON array.
    cors_origins: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["http://localhost:3000"])
    trusted_hosts: Annotated[list[str], NoDecode] = Field(default_factory=lambda: ["*"])
    max_request_bytes: int = 8 * 1024 * 1024  # invoices can carry document text

    # -- persistence ------------------------------------------------------- #
    database_url: str = "sqlite+aiosqlite:///./ledgermind.db"
    db_pool_size: int = 10
    db_max_overflow: int = 20
    db_pool_timeout: float = 10.0
    db_echo: bool = False
    redis_url: str | None = None

    # -- crypto / auth ----------------------------------------------------- #
    secret_key: str = DEV_PLACEHOLDER
    master_encryption_key: str = DEV_PLACEHOLDER
    access_token_ttl_seconds: int = 60 * 30
    refresh_token_ttl_seconds: int = 60 * 60 * 24 * 14
    jwt_algorithm: str = "HS256"
    jwt_issuer: str = "ledgermind"
    bcrypt_rounds: int = 12
    password_min_length: int = 12

    # -- AI provider ------------------------------------------------------- #
    ai_provider: Literal["offline", "anthropic"] = "offline"
    anthropic_api_key: str | None = None
    anthropic_base_url: str | None = None
    ai_model_fast: str = "claude-haiku-4-5-20251001"
    ai_model_smart: str = "claude-sonnet-5"
    ai_timeout_seconds: float = 60.0
    ai_max_attempts: int = 4
    ai_max_concurrency: int = 6
    ai_cache_enabled: bool = True

    # -- autonomy / risk appetite ----------------------------------------- #
    # Invoices at or below this amount that pass match + policy + risk with
    # high confidence may be auto-approved; everything else routes to a human.
    auto_approve_ceiling_major: float = 1000.0
    ai_confidence_floor: float = 0.80
    match_price_tolerance_pct: float = 2.0
    match_quantity_tolerance_pct: float = 0.0
    match_amount_tolerance_major: float = 1.0
    duplicate_window_days: int = 120

    # -- workers / jobs ---------------------------------------------------- #
    worker_concurrency: int = 6
    worker_poll_interval_seconds: float = 0.5
    job_lease_seconds: int = 120
    job_max_attempts: int = 5
    embed_worker: bool = True

    # -- integrations ------------------------------------------------------ #
    email_intake_signing_secret: str | None = None
    slack_signing_secret: str | None = None
    slack_bot_token: str | None = None
    accounting_sync_url: str | None = None
    accounting_sync_api_key: str | None = None
    outbound_webhook_signing_secret: str = DEV_PLACEHOLDER
    integration_sandbox: bool = True  # route external calls to the in-process mock

    # -- rate limiting ----------------------------------------------------- #
    api_rate_limit_per_minute: int = 600
    api_burst: int = 120
    auth_rate_limit_per_minute: int = 12

    # -- demo -------------------------------------------------------------- #
    enable_demo_data: bool = True

    @field_validator("cors_origins", "trusted_hosts", mode="before")
    @classmethod
    def _split_csv(cls, value):
        """Accept a comma-separated string, a JSON array, or a real list.

        CSV is what people actually write in a ``.env`` file or a compose
        manifest; a JSON array is what an orchestrator templating a config map
        tends to emit. Both are parsed here rather than relying on
        pydantic-settings' own decoding, which the ``NoDecode`` annotation on
        these fields deliberately disables.
        """
        if not isinstance(value, str):
            return value
        value = value.strip()
        if not value:
            return []
        if value.startswith("["):
            import json

            try:
                parsed = json.loads(value)
            except json.JSONDecodeError as exc:
                raise ValueError(f"expected a JSON array or a comma-separated list: {exc}") from exc
            if not isinstance(parsed, list):
                raise ValueError("expected a JSON array")
            return [str(item).strip() for item in parsed if str(item).strip()]
        return [item.strip() for item in value.split(",") if item.strip()]

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper(cls, value):
        return str(value).upper() if value else "INFO"

    @field_validator("database_url", mode="before")
    @classmethod
    def _normalise_db_url(cls, value):
        """Accept a plain managed-Postgres URL (Neon/Supabase/RDS) verbatim.

        Rewrites ``postgres(ql)://`` to the async driver and strips libpq-only
        query params (``sslmode``/``channel_binding``); TLS is applied via
        connect_args in the engine builder.
        """
        if not isinstance(value, str):
            return value
        url = value.strip()
        if url.startswith("postgres://"):
            url = "postgresql+asyncpg://" + url[len("postgres://") :]
        elif url.startswith("postgresql://"):
            url = "postgresql+asyncpg://" + url[len("postgresql://") :]
        if url.startswith("postgresql+asyncpg://") and "?" in url:
            base, _, query = url.partition("?")
            kept = [
                p for p in query.split("&")
                if p.split("=", 1)[0].lower() not in ("sslmode", "channel_binding", "ssl")
            ]
            url = base + (f"?{'&'.join(kept)}" if kept else "")
        return url

    @model_validator(mode="after")
    def _coherence(self) -> Settings:
        if self.ai_confidence_floor < 0 or self.ai_confidence_floor > 1:
            raise ValueError("ai_confidence_floor must be in [0, 1]")
        if self.auto_approve_ceiling_major < 0:
            raise ValueError("auto_approve_ceiling_major must be >= 0")
        return self

    @property
    def is_production(self) -> bool:
        return self.environment in ("production", "staging")

    @property
    def is_test(self) -> bool:
        return self.environment == "test"

    @property
    def uses_sqlite(self) -> bool:
        return self.database_url.startswith("sqlite")

    def validate_for_runtime(self) -> list[str]:
        problems: list[str] = []
        if self.is_production:
            if self.secret_key == DEV_PLACEHOLDER or len(self.secret_key) < 32:
                problems.append("LEDGERMIND_SECRET_KEY must be >=32 random bytes in production")
            if self.master_encryption_key == DEV_PLACEHOLDER or len(self.master_encryption_key) < 32:
                problems.append("LEDGERMIND_MASTER_ENCRYPTION_KEY must be set in production")
            if self.uses_sqlite:
                problems.append("SQLite unsupported in production; use PostgreSQL")
            if "*" in self.cors_origins:
                problems.append("LEDGERMIND_CORS_ORIGINS must not contain '*' in production")
            if self.debug_errors:
                problems.append("LEDGERMIND_DEBUG_ERRORS must be false in production")
            if self.outbound_webhook_signing_secret == DEV_PLACEHOLDER:
                problems.append("LEDGERMIND_OUTBOUND_WEBHOOK_SIGNING_SECRET must be set in production")
        if self.ai_provider == "anthropic" and not self.anthropic_api_key:
            problems.append("LEDGERMIND_AI_PROVIDER=anthropic requires LEDGERMIND_ANTHROPIC_API_KEY")
        return problems

    @property
    def sync_database_url(self) -> str:
        """The same database, reachable by a synchronous driver.

        Alembic executes DDL synchronously, so it cannot use the asyncpg /
        aiosqlite URL the application runs on. Deriving it here rather than
        configuring a second URL means the two can never drift apart.
        """
        url = self.database_url
        if url.startswith("sqlite+aiosqlite"):
            return url.replace("sqlite+aiosqlite", "sqlite")
        if "+asyncpg" in url:
            return url.replace("+asyncpg", "")
        return url


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


def reset_settings_cache() -> None:
    get_settings.cache_clear()


def settings_for_tests(**overrides) -> Settings:
    base: dict[str, object] = {
        "environment": "test",
        "database_url": "sqlite+aiosqlite:///:memory:",
        "ai_provider": "offline",
        "secret_key": "test-secret-key-at-least-32-bytes-long!!",
        "master_encryption_key": "test-master-key-at-least-32-bytes-long!",
        "outbound_webhook_signing_secret": "test-webhook-secret-at-least-16-chars",
        "log_level": "WARNING",
        "bcrypt_rounds": 4,
        "integration_sandbox": True,
    }
    base.update(overrides)
    return Settings(**base)  # type: ignore[arg-type]
