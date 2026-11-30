"""Password hashing and API-key secret handling.

bcrypt for passwords (slow, salted). SHA-256 for API-key secrets, which are
already high-entropy random tokens where a fast indexed lookup matters and a
slow KDF buys nothing. Verification runs a bcrypt comparison even for unknown
users so response timing does not reveal whether an account exists.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets

import bcrypt

_DUMMY_HASH = bcrypt.hashpw(b"ledgermind-timing-equaliser", bcrypt.gensalt(rounds=12))


def hash_password(password: str, *, rounds: int = 12) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=rounds)).decode("ascii")


def verify_password(password: str, hashed: str | None) -> bool:
    candidate = (hashed or "").encode("ascii") if hashed else _DUMMY_HASH
    try:
        result = bcrypt.checkpw(password.encode("utf-8"), candidate)
    except ValueError:
        result = False
    return result and hashed is not None


def generate_api_key(prefix: str = "lm") -> tuple[str, str, str]:
    """Return ``(full_secret, public_prefix, sha256_hash)``; the secret is shown once."""
    body = secrets.token_urlsafe(32)
    public = secrets.token_hex(4)
    full = f"{prefix}_{public}_{body}"
    return full, f"{prefix}_{public}", hash_api_key(full)


def hash_api_key(full_secret: str) -> str:
    return hashlib.sha256(full_secret.encode("utf-8")).hexdigest()


def verify_api_key(full_secret: str, stored_hash: str) -> bool:
    return hmac.compare_digest(hash_api_key(full_secret), stored_hash)


def extract_prefix(full_secret: str) -> str | None:
    parts = full_secret.split("_")
    return f"{parts[0]}_{parts[1]}" if len(parts) >= 3 else None
