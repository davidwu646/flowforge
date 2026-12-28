"""Tests for credential schemas, CRUD, rotation, references, and expiry."""

from __future__ import annotations

import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from flowforge import (
    CREDENTIAL_ROTATED_ACTION,
    CREDENTIAL_ROTATION_COMPLETED_ACTION,
    CredentialAlreadyExistsError,
    CredentialExpiredError,
    CredentialFieldSchema,
    CredentialManager,
    CredentialNotFoundError,
    CredentialRepositoryError,
    CredentialResolutionError,
    CredentialService,
    CredentialType,
    CredentialValidationError,
    CredentialVaultError,
    CredentialVersionNotFoundError,
    CredentialVersionRetiredError,
    InMemoryAuditLog,
    InMemoryCredentialRepository,
    InMemorySecretVault,
    ResolvedCredential,
    SecretNotFoundError,
    credential_vault_key,
    resolve_credential_references,
)


class FakeClock:
    def __init__(self, value: datetime) -> None:
        self.value = value

    def now(self) -> datetime:
        return self.value

    def advance(self, delta: timedelta) -> None:
        self.value = self.value + delta


class ReadOnlyVault:
    def __init__(self, inner: InMemorySecretVault) -> None:
        self._inner = inner

    def get(self, name: str) -> str:
        return self._inner.get(name)


class FailingCredentialRepository(InMemoryCredentialRepository):
    def __init__(self) -> None:
        super().__init__()
        self.fail_save = False

    def save(self, record, *, expected_version=None):
        if self.fail_save:
            raise RuntimeError("database error containing super-secret-value")
        return super().save(record, expected_version=expected_version)


class CredentialServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.now = datetime(2026, 1, 10, 12, 0, tzinfo=timezone.utc)
        self.clock = FakeClock(self.now)
        self.vault = InMemorySecretVault()
        self.repository = InMemoryCredentialRepository()
        self.audit = InMemoryAuditLog()
        self.service = CredentialService(
            self.vault,
            self.repository,
            audit_log=self.audit,
            clock=self.clock,
        )

    def test_create_api_key_stores_secret_in_vault_and_safe_metadata(self) -> None:
        record = self.service.create(
            "payments",
            "api_key",
            {
                "api_key": "sk-live-very-secret",
                "header_name": "X-API-Key",
                "header_prefix": "Bearer ",
            },
            description="Payments API",
        )

        self.assertEqual(record.name, "payments")
        self.assertIs(record.credential_type, CredentialType.API_KEY)
        self.assertEqual(record.current_version, 1)
        self.assertEqual(
            record.active_version.field_names,
            ("api_key", "header_name", "header_prefix"),
        )
        self.assertEqual(record.revision, 1)
        self.assertEqual(self.service.get("payments"), record)
        self.assertNotIn("sk-live-very-secret", repr(record))
        self.assertNotIn("sk-live-very-secret", json.dumps(record.to_dict()))

        raw = self.vault.get(credential_vault_key("payments", 1))
        stored = json.loads(raw)
        self.assertEqual(stored["api_key"], "sk-live-very-secret")
        self.assertIs(CredentialManager, CredentialService)

        with self.assertRaises(CredentialAlreadyExistsError):
            self.service.create("payments", "api_key", {"api_key": "second-secret"})
        with self.assertRaises(CredentialNotFoundError):
            self.service.get("does-not-exist")

    def test_create_all_builtin_types_and_arbitrary_custom_fields(self) -> None:
        basic = self.service.create(
            "database",
            CredentialType.BASIC_AUTH,
            {"username": "flowforge", "password": "db-password"},
        )
        oauth = self.service.create(
            "github",
            CredentialType.OAUTH2_CLIENT,
            {
                "client_id": "client-123",
                "client_secret": "client-secret",
                "token_url": "https://github.example/oauth/token",
                "scope": "repo read:user",
                "refresh_token": "refresh-secret",
            },
        )
        custom = self.service.create(
            "warehouse",
            "custom",
            {"endpoint": "https://warehouse.example", "signing_key": "sign-me"},
        )

        self.assertIs(basic.credential_type, CredentialType.BASIC_AUTH)
        self.assertIs(oauth.credential_type, CredentialType.OAUTH2_CLIENT)
        self.assertIs(custom.credential_type, CredentialType.CUSTOM)
        self.assertEqual(
            custom.active_version.field_names,
            ("endpoint", "signing_key"),
        )

    def test_schema_validation_errors_never_echo_secret_values(self) -> None:
        secret_value = "do-not-print-this-value"
        cases = [
            (
                "missing",
                "api_key",
                {"header_name": "X-Key"},
                "missing_required_field",
            ),
            (
                "unknown",
                "api_key",
                {"api_key": secret_value, "bonus": secret_value},
                "unknown_field",
            ),
            (
                "too_long",
                "api_key",
                {"api_key": secret_value * 400},
                "too_long",
            ),
            (
                "not_string",
                "basic_auth",
                {"username": "user", "password": 12345},
                None,
            ),
            (
                "wrong_url",
                "oauth2_client",
                {
                    "client_id": "client",
                    "client_secret": secret_value,
                    "token_url": "ftp://example.test/token",
                },
                "pattern_mismatch",
            ),
        ]
        for label, credential_type, fields, reason in cases:
            with self.subTest(label=label):
                with self.assertRaises(CredentialValidationError) as caught:
                    self.service.create(label, credential_type, fields)
                rendered = str(caught.exception) + repr(caught.exception.to_dict())
                self.assertNotIn(secret_value, rendered)
                if reason is not None:
                    self.assertEqual(caught.exception.details.get("reason"), reason)
        self.assertEqual(self.service.list(), [])

    def test_custom_credential_uses_explicit_field_schema(self) -> None:
        schema = {
            "endpoint": CredentialFieldSchema(
                "endpoint",
                pattern=r"^https://[^\s]+$",
            ),
            "signing_secret": CredentialFieldSchema("signing_secret", secret=True),
        }
        service = CredentialService(
            InMemorySecretVault(),
            custom_schema=schema,
            clock=self.clock,
        )

        with self.assertRaises(CredentialValidationError):
            service.create("hook", "custom", {"endpoint": "https://example.test"})
        with self.assertRaises(CredentialValidationError):
            service.create(
                "hook",
                "custom",
                {
                    "endpoint": "https://example.test",
                    "signing_secret": "sign",
                    "extra": "nope",
                },
            )

        record = service.create(
            "hook",
            "custom",
            {"endpoint": "https://example.test", "signing_secret": "sign"},
        )
        self.assertEqual(record.active_version.field_names, ("endpoint", "signing_secret"))

    def test_list_filters_by_type_sorts_names_and_paginates(self) -> None:
        self.service.create("zeta", "api_key", {"api_key": "z"})
        self.service.create("alpha", "basic_auth", {"username": "a", "password": "p"})
        self.service.create("beta", "api_key", {"api_key": "b"})

        names = [record.name for record in self.service.list()]
        self.assertEqual(names, ["alpha", "beta", "zeta"])
        self.assertEqual(
            [record.name for record in self.service.list(credential_type="api_key")],
            ["beta", "zeta"],
        )
        self.assertEqual(
            [record.name for record in self.service.list(limit=1, offset=1)],
            ["beta"],
        )
        with self.assertRaises(CredentialValidationError):
            self.service.list(limit=0)

    def test_update_metadata_and_partial_fields_preserve_optional_values(self) -> None:
        expiry = self.now + timedelta(days=10)
        self.service.create(
            "service",
            "api_key",
            {"api_key": "old-secret", "header_name": "X-Service-Key"},
        )
        updated = self.service.update(
            "service",
            description="Updated service key",
            expires_at=expiry,
        )
        self.assertEqual(updated.description, "Updated service key")
        self.assertEqual(updated.expires_at, expiry)
        self.assertEqual(
            self.service.resolve_reference("{{credential:service.api_key}}"),
            "old-secret",
        )

        rotated_in_place = self.service.update("service", {"api_key": "new-secret"})
        self.assertEqual(rotated_in_place.current_version, 1)
        self.assertEqual(
            self.service.resolve_reference("{{credential:service.api_key}}"),
            "new-secret",
        )
        self.assertEqual(
            self.service.resolve_reference("{{credential:service.header_name}}"),
            "X-Service-Key",
        )
        events = self.audit.list(action="credential.updated")
        self.assertEqual(len(events), 2)
        self.assertNotIn("new-secret", json.dumps([event.to_dict() for event in events]))

    def test_update_rolls_back_vault_when_repository_fails(self) -> None:
        repository = FailingCredentialRepository()
        service = CredentialService(self.vault, repository, clock=self.clock)
        service.create("rollback", "api_key", {"api_key": "old-safe-value"})
        repository.fail_save = True

        with self.assertRaises(CredentialRepositoryError) as caught:
            service.update("rollback", {"api_key": "super-secret-value"})
        self.assertNotIn("super-secret-value", repr(caught.exception.to_dict()))
        self.assertEqual(
            service.resolve_reference("{{credential:rollback.api_key}}"),
            "old-safe-value",
        )

    def test_delete_removes_all_versions_and_is_idempotent(self) -> None:
        self.service.create("temporary", "api_key", {"api_key": "v1-secret"})
        self.service.rotate("temporary", {"api_key": "v2-secret"})

        self.assertTrue(self.service.delete("temporary"))
        self.assertFalse(self.service.delete("temporary"))
        with self.assertRaises(CredentialNotFoundError):
            self.service.get("temporary")
        for version in (1, 2):
            with self.assertRaises(SecretNotFoundError):
                self.vault.get(credential_vault_key("temporary", version))
        self.assertEqual(self.audit.count(action="credential.deleted"), 1)

    def test_rotate_keeps_new_and_previous_versions_during_transition(self) -> None:
        expiry = self.now + timedelta(days=30)
        self.service.create(
            "rotating",
            "api_key",
            {"api_key": "old-secret", "header_name": "X-Rotate"},
            expires_at=expiry,
        )
        rotated = self.service.rotate(
            "rotating",
            {"api_key": "new-secret"},
            grace_period=timedelta(hours=2),
        )

        self.assertEqual(rotated.current_version, 2)
        self.assertEqual(rotated.previous_version, 1)
        self.assertEqual(rotated.expires_at, expiry)
        self.assertEqual(rotated.rotation_grace_until, self.now + timedelta(hours=2))
        self.assertEqual(len(rotated.versions), 2)
        self.assertEqual(
            self.service.resolve_reference("{{credential:rotating.api_key}}"),
            "new-secret",
        )
        old = self.service.resolve("rotating", version=1)
        self.assertEqual(old["api_key"], "old-secret")
        self.assertEqual(old["header_name"], "X-Rotate")
        current, previous = self.service.resolve_dual_key("rotating")
        self.assertEqual(current.version, 2)
        self.assertEqual(previous.version, 1)
        self.assertEqual(current["api_key"], "new-secret")
        self.assertEqual(previous["api_key"], "old-secret")

    def test_rotation_grace_expiry_blocks_previous_version(self) -> None:
        self.service.create("grace", "api_key", {"api_key": "old-secret"})
        self.service.rotate(
            "grace",
            {"api_key": "new-secret"},
            grace_period=timedelta(minutes=30),
        )
        self.assertEqual(
            self.service.resolve_reference("{{credential:grace.api_key}}"),
            "new-secret",
        )
        self.clock.advance(timedelta(minutes=31))

        with self.assertRaises(CredentialVersionRetiredError) as caught:
            self.service.resolve("grace", version=1)
        self.assertEqual(caught.exception.reason, "grace_expired")
        with self.assertRaises(CredentialVersionRetiredError):
            self.service.resolve_dual_key("grace")
        self.assertEqual(
            self.service.resolve_reference("{{credential:grace.api_key}}"),
            "new-secret",
        )

    def test_rotate_failure_removes_new_vault_version(self) -> None:
        repository = FailingCredentialRepository()
        service = CredentialService(self.vault, repository, clock=self.clock)
        service.create("rotate-fail", "api_key", {"api_key": "old-secret"})
        repository.fail_save = True

        with self.assertRaises(CredentialRepositoryError) as caught:
            service.rotate("rotate-fail", {"api_key": "new-secret"})
        self.assertNotIn("super-secret-value", repr(caught.exception.to_dict()))
        record = service.get("rotate-fail")
        self.assertEqual(record.current_version, 1)
        self.assertEqual(
            service.resolve_reference("{{credential:rotate-fail.api_key}}"),
            "old-secret",
        )
        with self.assertRaises(SecretNotFoundError):
            self.vault.get(credential_vault_key("rotate-fail", 2))

    def test_complete_rotation_retires_and_deletes_previous_secret(self) -> None:
        self.service.create("finish", "api_key", {"api_key": "old-secret"})
        self.service.rotate("finish", {"api_key": "new-secret"})
        completed = self.service.complete_rotation("finish", actor_id="operator-1")

        self.assertIsNone(completed.previous_version)
        self.assertIsNone(completed.rotation_grace_until)
        self.assertIsNotNone(completed.version_metadata(1).retired_at)
        with self.assertRaises(SecretNotFoundError):
            self.vault.get(credential_vault_key("finish", 1))
        with self.assertRaises(CredentialVersionRetiredError):
            self.service.resolve("finish", version=1)
        self.assertEqual(
            self.service.resolve_reference("{{credential:finish.api_key}}"),
            "new-secret",
        )
        self.assertEqual(self.service.complete_rotation("finish"), completed)
        self.assertEqual(
            self.audit.count(action=CREDENTIAL_ROTATION_COMPLETED_ACTION),
            1,
        )

    def test_rotation_audit_event_contains_no_secret_plaintext(self) -> None:
        self.service.create("audited", "api_key", {"api_key": "old-audit-secret"})
        self.service.rotate(
            "audited",
            {"api_key": "new-audit-secret"},
            actor_id="security-admin",
            request_id="req-42",
        )

        events = self.audit.list(action=CREDENTIAL_ROTATED_ACTION)
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event.actor_id, "security-admin")
        self.assertEqual(event.request_id, "req-42")
        self.assertEqual(event.metadata["old_version"], 1)
        self.assertEqual(event.metadata["new_version"], 2)
        self.assertEqual(event.metadata["changed_fields"], ("api_key",))
        rendered = json.dumps(event.to_dict(), sort_keys=True)
        self.assertNotIn("old-audit-secret", rendered)
        self.assertNotIn("new-audit-secret", rendered)

    def test_resolve_parameters_handles_exact_embedded_and_nested_values(self) -> None:
        self.service.create(
            "db",
            "basic_auth",
            {"username": "flowforge", "password": "p@ssword"},
        )
        parameters = {
            "password": "{{credential:db.password}}",
            "dsn": "postgres://{{ credential:db.username }}:{{credential:db.password}}@db/app",
            "tuple": (
                "{{credential:db.username}}",
                ["{{credential:db.password}}"],
            ),
            "workflow_template": "{{nodes.fetch.output.token}}",
            "literal": 7,
        }

        resolved = resolve_credential_references(parameters, self.service)
        self.assertEqual(resolved["password"], "p@ssword")
        self.assertEqual(resolved["dsn"], "postgres://flowforge:p@ssword@db/app")
        self.assertEqual(resolved["tuple"], ("flowforge", ["p@ssword"]))
        self.assertEqual(resolved["workflow_template"], "{{nodes.fetch.output.token}}")
        self.assertEqual(resolved["literal"], 7)
        self.assertIsInstance(resolved["tuple"], tuple)

    def test_resolve_reference_errors_are_safe_and_structured(self) -> None:
        self.service.create("safe", "api_key", {"api_key": "never-leak-this"})

        cases = [
            ("{{credential:safe.missing}}", "field_not_found"),
            ("{{credential:unknown.api_key}}", None),
            ("{{credential:safe.api_key}", "invalid_reference"),
            ("{{credential:safe}}", "invalid_reference"),
            ("{{nodes.fetch.output.value}}", "invalid_reference"),
        ]
        for reference, reason in cases:
            with self.subTest(reference=reference):
                with self.assertRaises(
                    (CredentialResolutionError, CredentialNotFoundError)
                ) as caught:
                    self.service.resolve_reference(reference)
                if reason is not None:
                    self.assertEqual(caught.exception.details.get("reason"), reason)
                self.assertNotIn("never-leak-this", str(caught.exception))
                self.assertNotIn("never-leak-this", repr(caught.exception.to_dict()))

    def test_expired_credentials_cannot_resolve_and_error_is_safe(self) -> None:
        self.service.create(
            "expiring",
            "api_key",
            {"api_key": "expiring-secret"},
            expires_at=self.now + timedelta(hours=1),
        )
        self.clock.advance(timedelta(hours=1))

        with self.assertRaises(CredentialExpiredError) as caught:
            self.service.resolve("expiring")
        self.assertNotIn("expiring-secret", str(caught.exception))
        self.assertNotIn("expiring-secret", repr(caught.exception.to_dict()))
        with self.assertRaises(CredentialVersionNotFoundError):
            self.service.resolve("expiring", version=9)

    def test_expiring_query_filters_sorts_and_can_include_expired(self) -> None:
        self.service.create(
            "expired-key",
            "api_key",
            {"api_key": "expired"},
            expires_at=self.now - timedelta(days=1),
        )
        self.service.create(
            "in-one-day",
            "api_key",
            {"api_key": "one"},
            expires_at=self.now + timedelta(days=1),
        )
        self.service.create(
            "in-five-days",
            "api_key",
            {"api_key": "five"},
            expires_at=self.now + timedelta(days=5),
        )
        self.service.create(
            "in-ten-days",
            "api_key",
            {"api_key": "ten"},
            expires_at=self.now + timedelta(days=10),
        )
        self.service.create("no-expiry", "api_key", {"api_key": "none"})

        soon = self.service.expiring(within=timedelta(days=7))
        self.assertEqual([record.name for record in soon], ["in-one-day", "in-five-days"])
        including_expired = self.service.expiring(
            within=timedelta(days=7),
            include_expired=True,
        )
        self.assertEqual(
            [record.name for record in including_expired],
            ["expired-key", "in-one-day", "in-five-days"],
        )
        self.assertEqual(
            [record.name for record in self.service.list_expired()],
            ["expired-key"],
        )
        with self.assertRaises(CredentialValidationError):
            self.service.expiring(within=timedelta(seconds=-1))

    def test_redaction_masks_references_sensitive_keys_and_resolved_values(self) -> None:
        self.service.create(
            "redact",
            "api_key",
            {"api_key": "sensitive-token-value"},
        )
        resolved = self.service.resolve("redact")
        self.assertNotIn("sensitive-token-value", repr(resolved))
        self.assertEqual(
            self.service.redact(resolved),
            {"api_key": "***"},
        )

        payload = {
            "Authorization": "Bearer abc",
            "message": "failed with sensitive-token-value and {{credential:redact.api_key}}",
            "safe": "unchanged",
            "items": ["prefix sensitive-token-value suffix"],
        }
        redacted = self.service.redact(payload, secrets=("sensitive-token-value",))
        self.assertEqual(redacted["Authorization"], "***")
        self.assertNotIn("sensitive-token-value", json.dumps(redacted))
        self.assertNotIn("credential:redact", json.dumps(redacted))
        self.assertEqual(redacted["safe"], "unchanged")
        self.assertIn("***", redacted["items"][0])

    def test_concurrent_create_allows_only_one_winner(self) -> None:
        def create_one(_: int):
            try:
                return self.service.create(
                    "concurrent",
                    "api_key",
                    {"api_key": "concurrent-secret"},
                )
            except CredentialAlreadyExistsError as exc:
                return exc

        with ThreadPoolExecutor(max_workers=8) as executor:
            results = list(executor.map(create_one, range(8)))
        successes = [item for item in results if not isinstance(item, Exception)]
        conflicts = [item for item in results if isinstance(item, Exception)]
        self.assertEqual(len(successes), 1)
        self.assertEqual(len(conflicts), 7)
        for conflict in conflicts:
            self.assertNotIn("concurrent-secret", str(conflict))
        self.assertEqual(len(self.service.list()), 1)

    def test_read_only_vault_blocks_create_and_rotate_without_leaking(self) -> None:
        read_only = CredentialService(
            ReadOnlyVault(self.vault),
            InMemoryCredentialRepository(),
            clock=self.clock,
        )
        with self.assertRaises(CredentialVaultError) as caught:
            read_only.create("readonly", "api_key", {"api_key": "readonly-secret"})
        self.assertEqual(caught.exception.reason, "vault_not_writable")
        self.assertNotIn("readonly-secret", str(caught.exception))

        self.service.create("existing", "api_key", {"api_key": "old-secret"})
        shared_read_only = CredentialService(
            ReadOnlyVault(self.vault),
            self.repository,
            clock=self.clock,
        )
        with self.assertRaises(CredentialVaultError):
            shared_read_only.rotate("existing", {"api_key": "new-secret"})
        self.assertEqual(
            self.service.resolve_reference("{{credential:existing.api_key}}"),
            "old-secret",
        )
        self.assertIsInstance(self.service.resolve("existing"), ResolvedCredential)


if __name__ == "__main__":
    unittest.main()
