"""Structured logging with mandatory redaction and context injection.

A hand-rolled formatter so that (1) redaction is unavoidable -- it runs here,
not at call sites; (2) correlation/tenant/actor ids are attached automatically
from contextvars; (3) Ledgermind errors serialise their ``code`` and ``details``
as structured fields, making "every policy_violation for tenant X" a one-line
query instead of a grep.
"""

from __future__ import annotations

import json
import logging
import sys
import traceback
from datetime import UTC, datetime
from typing import Any

from ledgermind.core.config import Settings
from ledgermind.core.context import current_context
from ledgermind.core.errors import LedgermindError
from ledgermind.core.redaction import scrub

_RESERVED = frozenset({
    "name", "msg", "args", "levelname", "levelno", "pathname", "filename", "module",
    "exc_info", "exc_text", "stack_info", "lineno", "funcName", "created", "msecs",
    "relativeCreated", "thread", "threadName", "processName", "process", "taskName",
    "message", "asctime",
})
_COLORS = {"DEBUG": "\033[36m", "INFO": "\033[32m", "WARNING": "\033[33m", "ERROR": "\033[31m", "CRITICAL": "\033[1;41m"}
_RESET = "\033[0m"


def _iso_timestamp(record: logging.LogRecord) -> str:
    """UTC ISO-8601 with milliseconds.

    Built from ``record.created`` rather than ``formatTime``: millisecond
    precision is not a ``strftime`` directive, so embedding one silently works
    on glibc and raises ``ValueError`` on Windows -- which takes the whole log
    line down, exactly when you most want it.
    """
    moment = datetime.fromtimestamp(record.created, tz=UTC)
    return f"{moment.strftime('%Y-%m-%dT%H:%M:%S')}.{int(record.msecs):03d}Z"


class JsonFormatter(logging.Formatter):
    def __init__(self, service: str, env: str) -> None:
        super().__init__()
        self.service = service
        self.env = env

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": _iso_timestamp(record),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
            "service": self.service,
            "env": self.env,
        }
        payload.update(current_context().logging_fields())
        for key, value in record.__dict__.items():
            if key not in _RESERVED and not key.startswith("_"):
                payload[key] = value
        if record.exc_info and record.exc_info[1] is not None:
            exc = record.exc_info[1]
            payload["error"] = {"type": type(exc).__name__, "message": str(exc)}
            if isinstance(exc, LedgermindError):
                payload["error"]["code"] = exc.code
                payload["error"]["details"] = exc.details
            payload["error"]["stack"] = "".join(traceback.format_exception(*record.exc_info, limit=12))[-4000:]
        safe = scrub(payload)
        try:
            return json.dumps(safe, default=str, separators=(",", ":"))
        except (TypeError, ValueError):
            return json.dumps({"ts": safe.get("ts"), "level": safe.get("level"), "msg": str(safe.get("msg"))})


class ConsoleFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        ctx = current_context()
        color = _COLORS.get(record.levelname, "")
        extras = {k: v for k, v in record.__dict__.items() if k not in _RESERVED and not k.startswith("_")}
        tail = " ".join(f"{k}={v}" for k, v in scrub(extras).items())
        corr = ctx.correlation_id[-8:] if ctx.correlation_id else "--------"
        line = (f"{color}{record.levelname:<8}{_RESET} {_iso_timestamp(record)[11:23]} "
                f"[{corr}] {record.name}: {scrub(record.getMessage())}")
        if tail:
            line += f"  {tail}"
        if record.exc_info:
            line += "\n" + "".join(traceback.format_exception(*record.exc_info, limit=8))
        return line


_CONFIGURED = False


def configure_logging(settings: Settings, *, force: bool = False) -> None:
    global _CONFIGURED
    if _CONFIGURED and not force:
        return
    handler = logging.StreamHandler(sys.stdout)
    if settings.log_format == "json":
        handler.setFormatter(JsonFormatter(settings.service_name, settings.environment))
    else:
        handler.setFormatter(ConsoleFormatter())
    root = logging.getLogger()
    for existing in list(root.handlers):
        root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(settings.log_level)
    for noisy, level in (
        ("uvicorn.access", logging.WARNING), ("uvicorn.error", logging.INFO),
        ("httpx", logging.WARNING), ("httpcore", logging.WARNING),
        ("sqlalchemy.engine", logging.WARNING), ("asyncio", logging.WARNING),
    ):
        logger = logging.getLogger(noisy)
        logger.handlers = []
        logger.propagate = True
        logger.setLevel(level)
    _CONFIGURED = True


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)
