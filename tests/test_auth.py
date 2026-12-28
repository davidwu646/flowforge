"""Standard-library tests for FlowForge API keys, scopes, and auth storage."""

from __future__ import annotations

import hashlib
import hmac
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone

from flowforge.domain.errors import ValidationError
from flowforge.auth import (
    ApiKeyExpiredError,
    ApiKeyHasher,
    ApiKeyMetadata,
    ApiKeyNotFoundError,
    ApiKeyRevokedError,
    InMemoryApiKeyService,
    InMemoryApiKeyStore,
    InsufficientScopeError,
    InvalidApiKeyError,
    Principal,
    PrincipalDisabledError,
    PrincipalNotFoundError,
    ScopeValidationError,
    intersect_scopes,
    parse_api_key,
    scope_satisfies,
    scopes_covered_by,
    validate_scope,
)

UTC = timezone.utc
T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def flip_last_character(value: str) -> str:
    replacement = "A" if value[-1] != "A" else "B"
    return f"{value[:-1]}{replacement}"


class ScopeTests(unittest.TestCase):
    def test_scope_validation_accepts_names_and_wildcards(self) -> None:
        valid = (
            "*",
            "workflows:read",
            "workflows:*",
            "workflows:runs:read",
            "organizations:teams:members:read",
            "workflows:read_all",
            "workflows:read-all",
        )
        for scope in valid:
            with self.subTest(scope=scope):
                self.assertEqual(validate_scope(scope), scope)

    def test_scope_validation_rejects_malformed_names(self) -> None:
        invalid = (
            "",
            "workflows",
            ":read",
            "workflows:",
            "Workflows:read",
            "workflows:Read",
            "workflows/read",
            "workflows:*:read",
            "workflows:read:*",
            "*:read",
            "work flows:read",
            "workflows:" + "a" * 130,
        )
        for scope in invalid:
            with self.subTest(scope=scope):
                with self.assertRaises(ScopeValidationError):
                    validate_scope(scope)

    def test_scope_satisfies_exact_resource_wildcard_and_global_wildcard(self) -> None:
        self.assertTrue(scope_satisfies("workflows:read", "workflows:read"))
        self.assertFalse(scope_satisfies("workflows:read", "workflows:write"))
        self.assertTrue(scope_satisfies("workflows:*", "workflows:read"))
        self.assertTrue(scope_satisfies("workflows:*", "workflows:runs:read"))
        self.assertFalse(scope_satisfies("workflows:*", "workflow:read"))
        self.assertFalse(scope_satisfies("workflows:read", "workflows:*"))
        self.assertTrue(scope_satisfies("*", "workflows:read"))
        self.assertTrue(scope_satisfies("*", "admin:users:write"))

        self.assertTrue(
            scopes_covered_by({"workflows:*"}, {"workflows:read", "workflows:write"})
        )
        self.assertFalse(
            scopes_covered_by({"workflows:read"}, {"workflows:read", "workflows:write"})
        )
        self.assertEqual(
            intersect_scopes({"workflows:*"}, {"workflows:read"}),
            frozenset({"workflows:read"}),
        )
        self.assertEqual(
            intersect_scopes({"workflows:read"}, {"workflows:write"}),
            frozenset(),
        )
        self.assertEqual(
            intersect_scopes({"workflows:*"}, {"workflows:*"}),
            frozenset({"workflows:*"}),
        )
        self.assertEqual(
            intersect_scopes({"workflows:read", "runs:read"}, {"workflows:read"}),
            frozenset({"workflows:read"}),
        )

    def test_principal_default_deny_and_require_scope(self) -> None:
        principal = Principal(
            principal_id="user-1",
            name="Ada",
            scopes=frozenset({"workflows:read", "workflows:*"}),
        )
        self.assertTrue(principal.has_scope("workflows:read"))
        self.assertTrue(principal.has_scope("workflows:runs:read"))
        self.assertFalse(principal.has_scope("admin:users:read"))
        principal.require_scope("workflows:read")
        with self.assertRaises(InsufficientScopeError) as caught:
            principal.require_scope("admin:users:read")
        self.assertEqual(caught.exception.code, "INSUFFICIENT_SCOPE")

        empty = Principal(principal_id="user-2", name="No Scopes", scopes=())
        self.assertFalse(empty.has_scope("workflows:read"))
        with self.assertRaises(InsufficientScopeError):
            empty.require_scope("workflows:read")

        disabled = Principal(
            principal_id="user-3",
            name="Disabled",
            scopes={"*"},
            enabled=False,
        )
        self.assertFalse(disabled.has_scope("workflows:read"))
        with self.assertRaises(PrincipalDisabledError):
            disabled.require_scope("workflows:read")

    def test_principal_and_metadata_are_immutable_and_validated(self) -> None:
        principal = Principal(
            principal_id="user-1",
            name="Ada",
            scopes=["workflows:read"],
        )
        with self.assertRaises(FrozenInstanceError):
            principal.name = "Changed"  # type: ignore[misc]
        with self.assertRaises(ScopeValidationError):
            Principal(principal_id="u", name="U", scopes=["invalid"])

        metadata = ApiKeyMetadata(
            key_id="key-1",
            principal_id="user-1",
            name="CI",
            scopes=("workflows:read",),
        )
        self.assertIsInstance(metadata.scopes, frozenset)
        self.assertFalse(hasattr(metadata, "secret"))
        self.assertFalse(hasattr(metadata, "secret_digest"))


class ApiKeyStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.now = T0
        self.hasher = ApiKeyHasher(
            iterations=100_000,
            salt_bytes=16,
            digest_bytes=32,
        )
        self.store = InMemoryApiKeyService(
            hasher=self.hasher,
            clock=lambda: self.now,
        )
        self.principal = self.store.set_principal(
            Principal(
                principal_id="user-1",
                name="Ada",
                scopes=frozenset({"workflows:*", "runs:read"}),
            )
        )

    def _create(self, **overrides: object):
        options: dict[str, object] = {
            "name": "CI deploy",
            "scopes": frozenset({"workflows:read", "runs:read"}),
        }
        options.update(overrides)
        return self.store.create_api_key(  # type: ignore[arg-type]
            self.principal,
            **options,
        )

    def test_create_and_verify_success_updates_last_used(self) -> None:
        created = self._create()
        self.assertIsInstance(self.store, InMemoryApiKeyStore)
        self.assertTrue(
            created.api_key.startswith(f"ffk_{created.key_id}."),
            created.api_key,
        )
        self.assertEqual(created.plaintext, created.api_key)
        self.assertEqual(created.key, created.api_key)

        parsed = parse_api_key(created.api_key)
        self.assertEqual(parsed.key_id, created.key_id)
        self.assertGreaterEqual(len(parsed.secret), 32)
        self.assertNotIn(parsed.secret, repr(parsed))

        initial_metadata = self.store.get_api_key(created.key_id)
        assert initial_metadata is not None
        self.assertIsNone(initial_metadata.last_used_at)
        self.now = T0 + timedelta(minutes=5)
        verified = self.store.verify_api_key(created.api_key)
        self.assertEqual(verified.principal_id, "user-1")
        self.assertTrue(verified.has_scope("workflows:read"))
        self.assertTrue(verified.has_scope("runs:read"))
        self.assertFalse(verified.has_scope("workflows:write"))

        metadata = self.store.get_api_key_metadata(created.key_id)
        self.assertIsNotNone(metadata)
        assert metadata is not None
        self.assertEqual(metadata.last_used_at, self.now)
        self.assertFalse(hasattr(metadata, "api_key"))
        self.assertFalse(hasattr(metadata, "plaintext"))
        self.assertFalse(hasattr(metadata, "secret_digest"))
        self.assertNotIn("plaintext", metadata.to_dict())

    def test_wrong_secret_and_malformed_keys_fail_without_leaking_secret(self) -> None:
        created = self._create()
        parsed = parse_api_key(created.api_key)
        wrong_secret = flip_last_character(parsed.secret)
        wrong_key = f"ffk_{created.key_id}.{wrong_secret}"

        with self.assertRaises(InvalidApiKeyError) as wrong:
            self.store.verify_api_key(wrong_key)
        self.assertEqual(wrong.exception.code, "INVALID_API_KEY")
        for rendered in (
            str(wrong.exception),
            repr(wrong.exception),
            str(wrong.exception.to_dict()),
        ):
            self.assertNotIn(wrong_secret, rendered)
            self.assertNotIn(created.api_key, rendered)

        with self.assertRaises(InvalidApiKeyError):
            self.store.verify_api_key(f"ffk_unknown-id.{parsed.secret}")

        malformed = (
            None,
            123,
            "",
            "plain-secret",
            "ffk_",
            f"ffk_{created.key_id}",
            f"ffk_.{parsed.secret}",
            f"ffk_bad id.{parsed.secret}",
            f"ffk_{created.key_id}.too-short",
            f"ffk_{created.key_id}.{parsed.secret}.extra",
            f"xx_{created.key_id}.{parsed.secret}",
            f"ffk_{created.key_id}.{'a' * 600}",
        )
        for candidate in malformed:
            with self.subTest(candidate=repr(candidate)[:40]):
                with self.assertRaises(InvalidApiKeyError) as caught:
                    self.store.verify_api_key(candidate)  # type: ignore[arg-type]
                self.assertNotIn(parsed.secret, str(caught.exception))

    def test_expired_key_fails_at_expiry_and_does_not_update_last_used(self) -> None:
        created = self._create(expires_at=T0 + timedelta(minutes=10))
        self.now = T0 + timedelta(minutes=9)
        verified = self.store.verify_api_key(created.api_key)
        self.assertEqual(verified.principal_id, "user-1")

        self.now = T0 + timedelta(minutes=10)
        with self.assertRaises(ApiKeyExpiredError) as caught:
            self.store.verify_api_key(created.api_key)
        self.assertEqual(caught.exception.code, "API_KEY_EXPIRED")
        self.assertEqual(caught.exception.reason, "expired")
        self.assertNotIn(
            parse_api_key(created.api_key).secret,
            str(caught.exception),
        )
        metadata = self.store.get_api_key(created.key_id)
        assert metadata is not None
        self.assertEqual(metadata.last_used_at, T0 + timedelta(minutes=9))
        self.assertTrue(metadata.is_expired(self.now))

        with self.assertRaises(ValidationError):
            self._create(expires_at=T0 + timedelta(minutes=10))

    def test_revoked_key_fails_and_revocation_is_idempotent(self) -> None:
        created = self._create()
        first = self.store.revoke_api_key(
            created.key_id,
            revoked_at=T0 + timedelta(minutes=1),
        )
        second = self.store.revoke_api_key(
            created.key_id,
            revoked_at=T0 + timedelta(minutes=2),
        )
        self.assertTrue(first.revoked)
        self.assertEqual(first.revoked_at, T0 + timedelta(minutes=1))
        self.assertEqual(second.revoked_at, T0 + timedelta(minutes=1))

        with self.assertRaises(ApiKeyRevokedError) as caught:
            self.store.verify_api_key(created.api_key)
        self.assertEqual(caught.exception.code, "API_KEY_REVOKED")
        self.assertEqual(caught.exception.reason, "revoked")

        with self.assertRaises(ApiKeyNotFoundError):
            self.store.revoke_api_key("missing-key")

    def test_disabled_principal_cannot_verify_existing_key(self) -> None:
        created = self._create()
        disabled = self.store.disable_principal(
            self.principal.principal_id,
            disabled_at=self.now,
        )
        self.assertFalse(disabled.enabled)
        self.assertEqual(disabled.disabled_at, self.now)

        with self.assertRaises(PrincipalDisabledError) as caught:
            self.store.verify_api_key(created.api_key)
        self.assertEqual(caught.exception.code, "PRINCIPAL_DISABLED")

        with self.assertRaises(PrincipalDisabledError):
            self._create(name="Blocked")

    def test_key_scopes_must_be_covered_by_principal_and_intersect(self) -> None:
        with self.assertRaises(ScopeValidationError):
            self._create(scopes=frozenset({"admin:users:read"}))

        wildcard_principal = Principal(
            principal_id="admin-1",
            name="Admin",
            scopes=frozenset({"workflows:*"}),
        )
        created = self.store.create_api_key(
            wildcard_principal,
            name="Reader",
            scopes=frozenset({"workflows:read"}),
        )
        verified = self.store.verify_api_key(created.api_key)
        self.assertEqual(verified.scopes, frozenset({"workflows:read"}))
        self.assertTrue(verified.has_scope("workflows:read"))
        self.assertFalse(verified.has_scope("workflows:write"))

    def test_store_contains_no_plaintext_and_metadata_exposes_no_secret_material(
        self,
    ) -> None:
        created = self._create()
        parsed = parse_api_key(created.api_key)
        metadata = self.store.get_api_key(created.key_id)
        assert metadata is not None

        self.assertNotIn(created.api_key, repr(self.store))
        self.assertNotIn(created.api_key, repr(created.metadata))
        for value in self.store.__dict__.values():
            self.assertNotIn(parsed.secret, repr(value))

        record = self.store._records[created.key_id]
        self.assertNotIn(parsed.secret, repr(record))
        self.assertNotIn(created.api_key, repr(record))
        self.assertIsInstance(record.secret_digest, bytes)
        self.assertIsInstance(record.secret_salt, bytes)
        self.assertNotEqual(record.secret_salt, parsed.secret.encode("utf-8"))
        expected_digest = hashlib.pbkdf2_hmac(
            "sha256",
            parsed.secret.encode("utf-8"),
            record.secret_salt,
            record.digest_iterations,
            dklen=len(record.secret_digest),
        )
        self.assertTrue(hmac.compare_digest(record.secret_digest, expected_digest))
        self.assertFalse(
            hmac.compare_digest(
                record.secret_digest,
                hashlib.sha256(parsed.secret.encode("utf-8")).digest(),
            )
        )

        serialized = metadata.to_dict()
        self.assertFalse(hasattr(metadata, "secret"))
        self.assertFalse(hasattr(metadata, "api_key"))
        for forbidden in (
            "secret",
            "secret_digest",
            "secret_salt",
            "api_key",
            "plaintext",
        ):
            self.assertNotIn(forbidden, serialized)
        rendered = repr(serialized)
        self.assertNotIn(parsed.secret, rendered)
        self.assertNotIn(created.api_key, rendered)

    def test_hasher_uses_unique_random_salts_for_identical_secrets(self) -> None:
        secret = "A" * 43
        digest_a, salt_a = self.hasher.hash_secret(secret)
        digest_b, salt_b = self.hasher.hash_secret(secret)
        self.assertNotEqual(salt_a, salt_b)
        self.assertNotEqual(digest_a, digest_b)

    def test_missing_principals_and_keys_raise_clear_errors(self) -> None:
        with self.assertRaises(PrincipalNotFoundError):
            self.store.create_api_key("missing-principal", name="CI")
        with self.assertRaises(PrincipalNotFoundError):
            self.store.disable_principal("missing-principal")
        self.assertIsNone(self.store.get_api_key("missing-key"))
        self.assertIsNone(self.store.get_principal("missing-principal"))
        self.assertEqual(self.store.list_api_keys("missing-principal"), [])

    def test_concurrent_creation_produces_unique_ids_and_valid_keys(self) -> None:
        workers = 8
        per_worker = 3
        total = workers * per_worker

        def create(index: int):
            return self.store.create_api_key(
                self.principal.principal_id,
                name=f"worker-{index}",
                scopes=frozenset({"workflows:read"}),
            )

        with ThreadPoolExecutor(max_workers=workers) as pool:
            created_keys = list(pool.map(create, range(total)))

        key_ids = [created.key_id for created in created_keys]
        plaintexts = [created.api_key for created in created_keys]
        self.assertEqual(len(set(key_ids)), total)
        self.assertEqual(len(set(plaintexts)), total)
        self.assertEqual(len(self.store.list_api_keys()), total)
        for created in created_keys:
            self.assertTrue(created.api_key.startswith(f"ffk_{created.key_id}."))
            verified = self.store.verify_api_key(created.api_key)
            self.assertEqual(verified.principal_id, "user-1")


if __name__ == "__main__":
    unittest.main()
