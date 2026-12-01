"""Encryption, password hashing, API keys, JWTs, webhook signatures and redaction.

Each of these protects a specific thing, and each test names the attack it
defeats. "It round-trips" is necessary but nowhere near sufficient.
"""

from __future__ import annotations

import time

import pytest

from ledgermind.core.config import settings_for_tests
from ledgermind.core.errors import (
    AuthenticationError,
    DataIntegrityError,
    WebhookSignatureError,
)
from ledgermind.core.redaction import PLACEHOLDER, redact_text, scrub
from ledgermind.infrastructure.crypto.encryption import Ciphertext, build_cipher
from ledgermind.infrastructure.crypto.passwords import (
    extract_prefix,
    generate_api_key,
    hash_password,
    verify_api_key,
    verify_password,
)
from ledgermind.infrastructure.crypto.signatures import compute_signature, verify_signature
from ledgermind.infrastructure.crypto.tokens import TokenService

MASTER = "unit-test-master-key-not-for-real-use-0123456789"
BANK = "021000021/123456789012"


class TestEnvelopeEncryption:
    def test_round_trip(self):
        cipher = build_cipher(MASTER)
        assert cipher.decrypt(cipher.encrypt(BANK, associated="ven_1"), associated="ven_1") == BANK

    def test_ciphertext_does_not_contain_the_plaintext(self):
        blob = build_cipher(MASTER).encrypt(BANK, associated="ven_1")
        assert BANK not in blob
        assert "123456789012" not in blob

    def test_each_encryption_uses_a_fresh_data_key_and_nonce(self):
        # Identical plaintext must not produce identical ciphertext, or an
        # observer can tell which vendors share a bank account.
        cipher = build_cipher(MASTER)
        assert cipher.encrypt(BANK, associated="ven_1") != cipher.encrypt(BANK, associated="ven_1")

    def test_ciphertext_cannot_be_moved_between_vendors(self):
        """The owning record id is the AEAD associated data.

        Without it, an attacker with database write access could copy vendor
        A's encrypted bank details onto vendor B and redirect B's payments --
        without ever decrypting anything.
        """
        cipher = build_cipher(MASTER)
        blob = cipher.encrypt(BANK, associated="ven_1")
        with pytest.raises(DataIntegrityError, match="authentication"):
            cipher.decrypt(blob, associated="ven_2")

    def test_a_tampered_ciphertext_is_rejected_not_silently_mangled(self):
        # AES-GCM authenticates as well as encrypts, so a flipped byte fails
        # loudly instead of decrypting to plausible garbage that then gets
        # written to a payment file.
        cipher = build_cipher(MASTER)
        blob = cipher.encrypt(BANK, associated="ven_1")
        corrupted = blob[:-4] + ("AAAA" if not blob.endswith("AAAA") else "BBBB")
        with pytest.raises(DataIntegrityError, match="ciphertext failed authentication"):
            cipher.decrypt(corrupted, associated="ven_1")

    def test_a_different_master_key_cannot_decrypt(self):
        blob = build_cipher(MASTER).encrypt(BANK, associated="ven_1")
        # The data key is wrapped by the root key, so the wrong master fails at
        # the unwrap step -- a distinct message from a corrupted ciphertext,
        # which is what tells an operator whether they have a key problem or a
        # storage problem.
        with pytest.raises(DataIntegrityError, match="data key failed authentication"):
            build_cipher("a-completely-different-master-key-9876543210").decrypt(
                blob, associated="ven_1")

    def test_ciphertext_serialises_to_a_single_storable_string(self):
        blob = build_cipher(MASTER).encrypt(BANK, associated="ven_1")
        assert isinstance(blob, str)
        parsed = Ciphertext.deserialise(blob)
        assert parsed.serialise() == blob


class TestPasswords:
    def test_hash_and_verify(self):
        hashed = hash_password("Gl4cier-Rhythm-Vault-2026", rounds=4)
        assert verify_password("Gl4cier-Rhythm-Vault-2026", hashed)
        assert not verify_password("wrong-password", hashed)

    def test_the_hash_is_salted(self):
        # Equal passwords must not produce equal hashes, or the database
        # reveals which users share a password.
        a = hash_password("same-password-here-1", rounds=4)
        b = hash_password("same-password-here-1", rounds=4)
        assert a != b

    def test_the_plaintext_never_appears_in_the_hash(self):
        assert "Gl4cier" not in hash_password("Gl4cier-Rhythm-Vault-2026", rounds=4)

    def test_verifying_against_a_missing_hash_is_false_not_an_error(self):
        # Login for a non-existent user must take the same path as a wrong
        # password, so the response cannot be used to enumerate accounts.
        assert not verify_password("anything", None)
        assert not verify_password("anything", "")

    def test_verifying_against_a_malformed_hash_is_false(self):
        assert not verify_password("anything", "not-a-bcrypt-hash")


class TestApiKeys:
    def test_the_secret_is_verifiable_only_against_its_own_hash(self):
        full, _prefix, stored = generate_api_key()
        assert verify_api_key(full, stored)
        other_full, _, _ = generate_api_key()
        assert not verify_api_key(other_full, stored)

    def test_the_prefix_is_recoverable_for_lookup(self):
        # The prefix lets the server find the row by index; the rest is the
        # secret, so the lookup never needs a table scan of hashes.
        full, prefix, _ = generate_api_key()
        assert extract_prefix(full) == prefix
        assert prefix in full

    def test_the_stored_hash_is_not_the_secret(self):
        full, _, stored = generate_api_key()
        assert stored != full
        assert full not in stored

    def test_keys_are_unique(self):
        assert len({generate_api_key()[0] for _ in range(50)}) == 50

    def test_a_malformed_key_yields_no_prefix(self):
        assert extract_prefix("garbage") is None
        assert extract_prefix("") is None


class TestTokens:
    def service(self, **overrides) -> TokenService:
        return TokenService(settings_for_tests(secret_key="unit-test-signing-key-0123456789",
                                               **overrides))

    def test_access_token_round_trip(self):
        tokens = self.service()
        token, _ = tokens.issue_access(subject="usr_1", tenant_id="ten_1", role="controller",
                                       token_version=1)
        claims = tokens.verify(token, expected_type="access")
        assert claims.subject == "usr_1"
        assert claims.tenant_id == "ten_1"
        assert claims.token_version == 1

    def test_a_refresh_token_is_not_accepted_as_an_access_token(self):
        """Token type confusion is a real escalation.

        A refresh token lives for weeks; if it were accepted wherever an
        access token is, stealing one would be equivalent to a long-lived
        session that password changes alone could not end.
        """
        tokens = self.service()
        refresh, _ = tokens.issue_refresh(subject="usr_1", tenant_id="ten_1",
                                          role="viewer", token_version=1)
        with pytest.raises(AuthenticationError):
            tokens.verify(refresh, expected_type="access")

    def test_a_token_signed_with_another_key_is_rejected(self):
        foreign, _ = TokenService(
            settings_for_tests(secret_key="a-totally-different-signing-key-xyz")
        ).issue_access(subject="usr_1", tenant_id="ten_1", role="owner", token_version=1)
        with pytest.raises(AuthenticationError):
            self.service().verify(foreign, expected_type="access")

    def test_a_tampered_token_is_rejected(self):
        tokens = self.service()
        token, _ = tokens.issue_access(subject="usr_1", tenant_id="ten_1", role="viewer",
                                       token_version=1)
        head, payload, signature = token.split(".")
        with pytest.raises(AuthenticationError):
            tokens.verify(f"{head}.{payload}x.{signature}", expected_type="access")

    def test_an_expired_token_is_rejected(self):
        tokens = self.service(access_token_ttl_seconds=-5)
        token, _ = tokens.issue_access(subject="usr_1", tenant_id="ten_1", role="viewer",
                                       token_version=1)
        with pytest.raises(AuthenticationError):
            tokens.verify(token, expected_type="access")

    def test_garbage_input_is_an_auth_error_not_a_crash(self):
        for junk in ("", "not.a.token", "a.b", "....."):
            with pytest.raises(AuthenticationError):
                self.service().verify(junk, expected_type="access")


class TestWebhookSignatures:
    SECRET = "webhook-signing-secret-for-unit-tests"

    def sign(self, body: bytes, *, at: int | None = None) -> tuple[str, str]:
        timestamp = str(at or int(time.time()))
        return compute_signature(self.SECRET, body, timestamp), timestamp

    def test_a_correctly_signed_request_passes(self):
        body = b'{"event_id":"e1","amount":"100.00"}'
        signature, timestamp = self.sign(body)
        verify_signature(self.SECRET, body, signature, timestamp)

    def test_a_modified_body_fails(self):
        # The attack: intercept a legitimate webhook and change the amount.
        body = b'{"event_id":"e1","amount":"100.00"}'
        signature, timestamp = self.sign(body)
        with pytest.raises(WebhookSignatureError):
            verify_signature(self.SECRET, body.replace(b"100.00", b"99999.00"),
                             signature, timestamp)

    def test_an_old_timestamp_fails_even_with_a_valid_signature(self):
        # Replay defence: a captured request must not work tomorrow.
        body = b'{"event_id":"e1"}'
        signature, timestamp = self.sign(body, at=int(time.time()) - 4000)
        with pytest.raises(WebhookSignatureError):
            verify_signature(self.SECRET, body, signature, timestamp)

    def test_a_future_timestamp_fails(self):
        # Pre-signing far ahead would defeat the expiry window entirely.
        body = b'{"event_id":"e1"}'
        signature, timestamp = self.sign(body, at=int(time.time()) + 4000)
        with pytest.raises(WebhookSignatureError):
            verify_signature(self.SECRET, body, signature, timestamp)

    def test_the_timestamp_is_inside_the_signature(self):
        # Otherwise an attacker could keep a valid signature and simply swap
        # the timestamp header to refresh it.
        body = b'{"event_id":"e1"}'
        now = int(time.time())
        signature, _ = self.sign(body, at=now)
        with pytest.raises(WebhookSignatureError):
            verify_signature(self.SECRET, body, signature, str(now - 10))

    def test_the_wrong_secret_fails(self):
        body = b'{"event_id":"e1"}'
        signature, timestamp = self.sign(body)
        with pytest.raises(WebhookSignatureError):
            verify_signature("a-different-secret-entirely", body, signature, timestamp)

    def test_a_missing_header_fails_closed(self):
        body = b'{"event_id":"e1"}'
        _, timestamp = self.sign(body)
        with pytest.raises(WebhookSignatureError):
            verify_signature(self.SECRET, body, None, timestamp)
        with pytest.raises(WebhookSignatureError):
            verify_signature(self.SECRET, body, "v1=deadbeef", None)

    def test_no_configured_secret_rejects_everything(self):
        # An unsigned intake endpoint would let anyone inject invoices, so a
        # missing secret must fail closed rather than skip verification.
        body = b'{"event_id":"e1"}'
        signature, timestamp = self.sign(body)
        with pytest.raises(WebhookSignatureError):
            verify_signature("", body, signature, timestamp)

    def test_a_non_numeric_timestamp_fails(self):
        body = b'{"event_id":"e1"}'
        signature, _ = self.sign(body)
        with pytest.raises(WebhookSignatureError):
            verify_signature(self.SECRET, body, signature, "not-a-timestamp")


class TestRedaction:
    def test_sensitive_keys_are_replaced_entirely(self):
        clean = scrub({"password": "hunter2", "api_key": "lm_live_abc", "invoice_id": "inv_1"})
        assert clean["password"] == PLACEHOLDER
        assert clean["api_key"] == PLACEHOLDER
        assert clean["invoice_id"] == "inv_1", "non-sensitive fields must survive"

    def test_redaction_reaches_into_nested_structures(self):
        clean = scrub({"vendor": {"bank": {"account_number": "123456789012"}}})
        assert clean["vendor"]["bank"]["account_number"] == PLACEHOLDER

    def test_redaction_handles_lists(self):
        clean = scrub([{"secret": "s1"}, {"secret": "s2"}])
        assert all(item["secret"] == PLACEHOLDER for item in clean)

    def test_key_matching_is_case_insensitive(self):
        assert scrub({"Authorization": "Bearer abc"})["Authorization"] == PLACEHOLDER

    def test_free_text_secrets_are_masked_too(self):
        # Secrets leak through messages, not just structured fields: an
        # exception quoting a DSN, a log line echoing a query string.
        assert "hunter2" not in redact_text("login failed for password=hunter2")
        assert "s3cr3t" not in redact_text("retrying with secret=s3cr3t")

    def test_a_password_inside_a_connection_string_is_masked(self):
        # The most common real leak: a driver error that quotes the whole DSN.
        leaked = redact_text("could not connect: postgresql://owner:npg_LIVE_SECRET@h/db")
        assert "npg_LIVE_SECRET" not in leaked
        assert "owner" in leaked, "the non-secret part stays readable for debugging"

    def test_ordinary_words_containing_a_key_name_are_untouched(self):
        # Over-redaction destroys the logs' usefulness, which is its own
        # outage: "tokenizer" and "passwords policy" are not secrets.
        intact = redact_text("the tokenizer failed; see the passwords policy doc")
        assert "tokenizer" in intact
        assert "passwords policy" in intact

    def test_deeply_recursive_input_does_not_hang(self):
        # A hostile or buggy payload must not turn a log write into a DoS.
        nested: dict = {"k": "v"}
        for _ in range(50):
            nested = {"child": nested}
        scrub(nested)

    def test_non_dict_scalars_pass_through(self):
        assert scrub(42) == 42
        assert scrub(None) is None
        assert scrub(True) is True
