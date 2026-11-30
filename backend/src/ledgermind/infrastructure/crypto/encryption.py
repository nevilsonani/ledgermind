"""Envelope encryption for vendor bank details and integration credentials.

These are the two secrets whose disclosure causes direct financial loss, so
they get KMS-shaped protection: a fresh 256-bit AES-GCM data key per secret,
itself wrapped by an HKDF-derived root key behind a ``KeyProvider`` port.
Swapping ``LocalKeyProvider`` for AWS KMS / GCP KMS later is a one-class change
and nothing above this module moves.

Authenticated encryption (GCM) with the owning record's id as associated data
means a ciphertext cannot be silently moved from one vendor to another -- a
tampered or transplanted row fails loudly on decrypt instead of quietly paying
the wrong bank account.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
from dataclasses import dataclass
from typing import Protocol

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from ledgermind.core.errors import DataIntegrityError

_VERSION = b"\x01"
_NONCE_BYTES = 12
_KEY_BYTES = 32


class KeyProvider(Protocol):
    def wrap(self, data_key: bytes) -> bytes: ...
    def unwrap(self, wrapped: bytes) -> bytes: ...
    @property
    def key_id(self) -> str: ...


class LocalKeyProvider:
    """Derives a root wrapping key from the master secret via HKDF-SHA256."""

    def __init__(self, master_key: str) -> None:
        if not master_key or len(master_key) < 16:
            raise ValueError("master key must be at least 16 characters")
        self._root = _hkdf(master_key.encode("utf-8"), b"ledgermind-root-wrap-v1", _KEY_BYTES)
        self._key_id = "local:" + hashlib.sha256(self._root).hexdigest()[:12]

    @property
    def key_id(self) -> str:
        return self._key_id

    def wrap(self, data_key: bytes) -> bytes:
        aes = AESGCM(self._root)
        nonce = os.urandom(_NONCE_BYTES)
        return nonce + aes.encrypt(nonce, data_key, b"ledgermind-wrap")

    def unwrap(self, wrapped: bytes) -> bytes:
        nonce, ct = wrapped[:_NONCE_BYTES], wrapped[_NONCE_BYTES:]
        try:
            return AESGCM(self._root).decrypt(nonce, ct, b"ledgermind-wrap")
        except InvalidTag as exc:
            raise DataIntegrityError("wrapped data key failed authentication") from exc


def _hkdf(ikm: bytes, info: bytes, length: int) -> bytes:
    prk = hmac.new(b"ledgermind-hkdf-salt", ikm, hashlib.sha256).digest()
    okm = b""
    block = b""
    counter = 1
    while len(okm) < length:
        block = hmac.new(prk, block + info + bytes([counter]), hashlib.sha256).digest()
        okm += block
        counter += 1
    return okm[:length]


@dataclass(frozen=True, slots=True)
class Ciphertext:
    key_id: str
    wrapped_data_key: bytes
    nonce: bytes
    ciphertext: bytes

    def serialise(self) -> str:
        parts = [_VERSION, self.key_id.encode("utf-8"), self.wrapped_data_key, self.nonce, self.ciphertext]
        return b"\x1f".join(base64.b64encode(p) for p in parts).decode("ascii")

    @classmethod
    def deserialise(cls, blob: str) -> Ciphertext:
        try:
            raw = [base64.b64decode(p) for p in blob.encode("ascii").split(b"\x1f")]
        except (ValueError, UnicodeEncodeError) as exc:
            raise DataIntegrityError("ciphertext envelope is malformed") from exc
        if len(raw) != 5 or raw[0] != _VERSION:
            raise DataIntegrityError("unsupported ciphertext envelope version")
        return cls(raw[1].decode("utf-8"), raw[2], raw[3], raw[4])


class SecretCipher:
    def __init__(self, provider: KeyProvider) -> None:
        self._provider = provider

    def encrypt(self, plaintext: str, *, associated: str = "") -> str:
        data_key = os.urandom(_KEY_BYTES)
        nonce = os.urandom(_NONCE_BYTES)
        ct = AESGCM(data_key).encrypt(nonce, plaintext.encode("utf-8"), associated.encode("utf-8"))
        return Ciphertext(self._provider.key_id, self._provider.wrap(data_key), nonce, ct).serialise()

    def decrypt(self, blob: str, *, associated: str = "") -> str:
        env = Ciphertext.deserialise(blob)
        data_key = self._provider.unwrap(env.wrapped_data_key)
        try:
            return AESGCM(data_key).decrypt(env.nonce, env.ciphertext, associated.encode("utf-8")).decode("utf-8")
        except InvalidTag as exc:
            raise DataIntegrityError("secret ciphertext failed authentication") from exc


def build_cipher(master_key: str) -> SecretCipher:
    return SecretCipher(LocalKeyProvider(master_key))
