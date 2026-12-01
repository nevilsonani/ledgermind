"""Redaction for logs and generic API echoes.

Ledgermind stores vendor bank details, tax ids and integration tokens -- a leak
of any of these to a log aggregator is a serious incident. Redaction runs
inside the log formatter, so no code path (including third-party libraries that
log request bodies) can emit one of these in the clear. Full values live only
in the encrypted columns and are served through scoped, audited endpoints.
"""

from __future__ import annotations

import re
from typing import Any

MASK = "*"
PLACEHOLDER = "[REDACTED]"
_MAX_DEPTH = 8
_MAX_SEQ = 200

_PATTERNS: tuple[tuple[str, re.Pattern[str], int], ...] = (
    ("iban", re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9]{10,30}\b"), 4),
    ("card", re.compile(r"\b(?:\d[ -]?){13,19}\b"), 0),
    ("us_bank_account", re.compile(r"\b\d{8,17}\b"), 0),
    ("us_routing", re.compile(r"\b\d{9}\b"), 2),
    ("ssn_ein", re.compile(r"\b\d{2,3}[- ]?\d{2}[- ]?\d{4}\b"), 0),
    ("slack_token", re.compile(r"\bxox[abprs]-[A-Za-z0-9\-]{10,}\b"), 5),
    ("bearer", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]{16,}"), 0),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\b"), 3),
    ("api_key", re.compile(r"\b(?:sk|pk|rk|lm)_[A-Za-z0-9_\-]{16,}\b"), 3),
)

_SENSITIVE_KEYS = frozenset({
    "password", "passwd", "secret", "token", "access_token", "refresh_token",
    "api_key", "apikey", "authorization", "auth", "cookie", "secret_key",
    "master_encryption_key", "anthropic_api_key", "bank_account_number",
    "account_number", "routing_number", "iban", "swift", "tax_id", "signing_secret",
    "encrypted", "password_hash", "slack_bot_token",
})


def mask_value(value: str, keep_prefix: int = 0) -> str:
    if not value:
        return value
    keep = max(0, min(keep_prefix, len(value)))
    return value[:keep] + MASK * (len(value) - keep)


# Secrets also arrive inline in prose: an exception message quoting a DSN, a
# log line echoing a query string. Pattern-matching the *shape* of a secret
# (below) misses these, because "hunter2" looks like an ordinary word -- what
# gives it away is the key next to it.
_INLINE_ASSIGNMENT = re.compile(
    r"(?i)\b(" + "|".join([
        "password", "passwd", "pwd", "secret", "secret_key", "signing_secret",
        "token", "access_token", "refresh_token", "api_key", "apikey",
        "authorization", "auth_token", "client_secret",
    ]) + r")(\s*[=:]\s*)(\"?)([^\s,;&\"']{1,200})"
)

# A password embedded in a URL's userinfo: postgresql://user:pw@host/db.
_URL_CREDENTIALS = re.compile(r"://([^:/@\s]+):([^@/\s]{1,200})@")


def _redact_inline(text: str) -> str:
    def assignment(match: re.Match[str]) -> str:
        # The value is matched only so it can be dropped -- the key and the
        # separator are kept so the log line still reads sensibly.
        key, separator, quote, _value = match.groups()
        return f"{key}{separator}{quote}{PLACEHOLDER}"

    text = _INLINE_ASSIGNMENT.sub(assignment, text)
    return _URL_CREDENTIALS.sub(lambda m: f"://{m.group(1)}:{PLACEHOLDER}@", text)


def redact_text(text: str) -> str:
    if not text:
        return text
    text = _redact_inline(text)
    spans: list[tuple[int, int, str]] = []
    for _name, pattern, keep in _PATTERNS:
        for match in pattern.finditer(text):
            spans.append((match.start(), match.end(), mask_value(match.group(0), keep)))
    if not spans:
        return text
    spans.sort(key=lambda s: (s[0], -s[1]))
    merged: list[tuple[int, int, str]] = []
    for start, end, rep in spans:
        if merged and start < merged[-1][1]:
            continue
        merged.append((start, end, rep))
    out = text
    for start, end, rep in reversed(merged):
        out = out[:start] + rep + out[end:]
    return out


def _is_sensitive_key(key: str) -> bool:
    low = key.lower()
    if low in _SENSITIVE_KEYS:
        return True
    return any(t in low for t in ("password", "secret", "token", "api_key", "apikey", "account_number", "routing"))


def scrub(value: Any, _depth: int = 0) -> Any:
    if _depth > _MAX_DEPTH:
        return "[TRUNCATED_DEPTH]"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, bytes):
        return f"[{len(value)} bytes]"
    if isinstance(value, dict):
        out: dict[Any, Any] = {}
        for i, (k, v) in enumerate(value.items()):
            if i >= _MAX_SEQ:
                out["__truncated__"] = f"{len(value) - _MAX_SEQ} more keys"
                break
            out[k] = PLACEHOLDER if isinstance(k, str) and _is_sensitive_key(k) else scrub(v, _depth + 1)
        return out
    if isinstance(value, (list, tuple, set, frozenset)):
        items = list(value)[:_MAX_SEQ]
        scrubbed = [scrub(v, _depth + 1) for v in items]
        if len(value) > _MAX_SEQ:
            scrubbed.append(f"[{len(value) - _MAX_SEQ} more]")
        return scrubbed
    return redact_text(str(value))


def truncate(text: str, limit: int = 2000, suffix: str = "...[truncated]") -> str:
    if text is None or len(text) <= limit:
        return text
    return text[: max(0, limit - len(suffix))] + suffix


def preview(text: str, limit: int = 240) -> str:
    return truncate(redact_text(" ".join((text or "").split())), limit)
