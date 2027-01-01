"""Unit tests for environment models, validation, hashing, and secret masking."""

from __future__ import annotations

import unittest
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone

from flowforge.environments import (
    DeployAction,
    DeploymentRecord,
    EnvVariable,
    Environment,
    EnvironmentTier,
    EnvironmentValidationError,
    Promotion,
    PromotionStatus,
    ProtectionLevel,
    SECRET_PLACEHOLDER,
    SnapshotValidationError,
    VariableValidationError,
    WorkflowSnapshot,
    canonical_json,
    coerce_deploy_action,
    coerce_protection_level,
    coerce_promotion_status,
    coerce_tier,
    content_sha256,
    default_protection_level,
    format_utc,
    parse_utc,
    thaw_json,
    validate_environment_id,
    validate_sha256,
    validate_variable_key,
)

UTC = timezone.utc
T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def make_environment(**overrides: object) -> Environment:
    values: dict[str, object] = {
        "id": "prod",
        "name": "Production",
        "tier": EnvironmentTier.PROD,
        "protection_level": ProtectionLevel.STRICT,
        "created_at": T0,
        "description": "Primary production",
    }
    values.update(overrides)
    return Environment(**values)  # type: ignore[arg-type]


def make_variable(**overrides: object) -> EnvVariable:
    values: dict[str, object] = {
        "key": "DATABASE_URL",
        "value": "postgres://localhost/db",
        "secret": False,
        "updated_at": T0,
        "updated_by": "alice",
    }
    values.update(overrides)
    return EnvVariable(**values)  # type: ignore[arg-type]


def make_snapshot(**overrides: object) -> WorkflowSnapshot:
    values: dict[str, object] = {
        "workflow_id": "wf-1",
        "version": "v1",
        "content": {"nodes": [], "name": "demo"},
        "created_at": T0,
        "created_by": "alice",
        "source_environment": "dev",
    }
    values.update(overrides)
    return WorkflowSnapshot(**values)  # type: ignore[arg-type]


class EnvironmentIdValidationTests(unittest.TestCase):
    def test_accepts_simple_slug(self) -> None:
        self.assertEqual(validate_environment_id("prod"), "prod")

    def test_accepts_hyphenated_slug(self) -> None:
        self.assertEqual(validate_environment_id("us-east-1"), "us-east-1")

    def test_accepts_single_character(self) -> None:
        self.assertEqual(validate_environment_id("a"), "a")

    def test_rejects_uppercase(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            validate_environment_id("Prod")

    def test_rejects_leading_digit(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            validate_environment_id("1prod")

    def test_rejects_leading_hyphen(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            validate_environment_id("-prod")

    def test_rejects_trailing_hyphen(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            validate_environment_id("prod-")

    def test_rejects_double_hyphen(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            validate_environment_id("us--east")

    def test_rejects_underscore(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            validate_environment_id("us_east")

    def test_rejects_space(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            validate_environment_id("us east")

    def test_rejects_empty(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            validate_environment_id("")

    def test_rejects_non_string(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            validate_environment_id(123)  # type: ignore[arg-type]

    def test_rejects_too_long(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            validate_environment_id("a" * 65)

    def test_accepts_max_length(self) -> None:
        value = "a" + "b" * 63
        self.assertEqual(validate_environment_id(value), value)


class VariableKeyValidationTests(unittest.TestCase):
    def test_accepts_upper_snake(self) -> None:
        self.assertEqual(validate_variable_key("DATABASE_URL"), "DATABASE_URL")

    def test_accepts_single_letter(self) -> None:
        self.assertEqual(validate_variable_key("A"), "A")

    def test_accepts_digits_in_segments(self) -> None:
        self.assertEqual(validate_variable_key("S3_BUCKET_2"), "S3_BUCKET_2")

    def test_rejects_lowercase(self) -> None:
        with self.assertRaises(VariableValidationError):
            validate_variable_key("database_url")

    def test_rejects_camel_case(self) -> None:
        with self.assertRaises(VariableValidationError):
            validate_variable_key("DatabaseUrl")

    def test_rejects_leading_underscore(self) -> None:
        with self.assertRaises(VariableValidationError):
            validate_variable_key("_PRIVATE")

    def test_rejects_trailing_underscore(self) -> None:
        with self.assertRaises(VariableValidationError):
            validate_variable_key("PRIVATE_")

    def test_rejects_double_underscore(self) -> None:
        with self.assertRaises(VariableValidationError):
            validate_variable_key("A__B")

    def test_rejects_leading_digit(self) -> None:
        with self.assertRaises(VariableValidationError):
            validate_variable_key("2FA_KEY")

    def test_rejects_hyphen(self) -> None:
        with self.assertRaises(VariableValidationError):
            validate_variable_key("DATABASE-URL")

    def test_rejects_space(self) -> None:
        with self.assertRaises(VariableValidationError):
            validate_variable_key("DATABASE URL")

    def test_rejects_empty(self) -> None:
        with self.assertRaises(VariableValidationError):
            validate_variable_key("")

    def test_rejects_non_string(self) -> None:
        with self.assertRaises(VariableValidationError):
            validate_variable_key(None)  # type: ignore[arg-type]

    def test_rejects_too_long(self) -> None:
        with self.assertRaises(VariableValidationError):
            validate_variable_key("A" * 65)

    def test_accepts_max_length(self) -> None:
        value = "A" * 64
        self.assertEqual(validate_variable_key(value), value)


class CoercionAndUtilityTests(unittest.TestCase):
    def test_coerce_tier_values(self) -> None:
        self.assertIs(coerce_tier("dev"), EnvironmentTier.DEV)
        self.assertIs(coerce_tier("STAGING"), EnvironmentTier.STAGING)
        self.assertIs(coerce_tier(EnvironmentTier.PROD), EnvironmentTier.PROD)

    def test_coerce_tier_rejects_invalid(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            coerce_tier("production")
        with self.assertRaises(EnvironmentValidationError):
            coerce_tier(1)  # type: ignore[arg-type]

    def test_coerce_protection_values(self) -> None:
        self.assertIs(coerce_protection_level("none"), ProtectionLevel.NONE)
        self.assertIs(coerce_protection_level("Strict"), ProtectionLevel.STRICT)

    def test_coerce_protection_rejects_invalid(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            coerce_protection_level("high")
        with self.assertRaises(EnvironmentValidationError):
            coerce_protection_level(None)  # type: ignore[arg-type]

    def test_coerce_promotion_status_values(self) -> None:
        self.assertIs(coerce_promotion_status("pending"), PromotionStatus.PENDING)
        self.assertIs(coerce_promotion_status("ROLLED_BACK"), PromotionStatus.ROLLED_BACK)

    def test_coerce_promotion_status_rejects_invalid(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            coerce_promotion_status("cancelled")
        with self.assertRaises(EnvironmentValidationError):
            coerce_promotion_status(1)  # type: ignore[arg-type]

    def test_coerce_deploy_action_values(self) -> None:
        self.assertIs(coerce_deploy_action("deploy"), DeployAction.DEPLOY)
        self.assertIs(coerce_deploy_action("rollback"), DeployAction.ROLLBACK)

    def test_coerce_deploy_action_rejects_invalid(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            coerce_deploy_action("restart")
        with self.assertRaises(EnvironmentValidationError):
            coerce_deploy_action(None)  # type: ignore[arg-type]

    def test_default_protection_levels(self) -> None:
        self.assertIs(default_protection_level("dev"), ProtectionLevel.NONE)
        self.assertIs(default_protection_level("staging"), ProtectionLevel.STANDARD)
        self.assertIs(default_protection_level("prod"), ProtectionLevel.STRICT)
        self.assertIs(default_protection_level("custom"), ProtectionLevel.STANDARD)

    def test_parse_utc_accepts_string(self) -> None:
        self.assertEqual(parse_utc("2026-01-01T12:00:00Z", field_name="ts"), T0)

    def test_parse_utc_rejects_bad_string(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            parse_utc("not-a-date", field_name="ts")

    def test_parse_utc_rejects_non_string(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            parse_utc(12, field_name="ts")

    def test_format_utc_none(self) -> None:
        self.assertIsNone(format_utc(None))

    def test_format_utc_stable(self) -> None:
        self.assertEqual(format_utc(T0), "2026-01-01T12:00:00.000000+00:00")

    def test_validate_sha256_accepts_digest(self) -> None:
        digest = "a" * 64
        self.assertEqual(validate_sha256(digest), digest)

    def test_validate_sha256_rejects_uppercase(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            validate_sha256("A" * 64)

    def test_validate_sha256_rejects_short(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            validate_sha256("abc")

    def test_canonical_json_is_key_order_independent(self) -> None:
        self.assertEqual(canonical_json({"b": 1, "a": 2}), '{"a":2,"b":1}')

    def test_content_sha256_is_key_order_independent(self) -> None:
        left = content_sha256({"b": {"y": 1, "x": 2}, "a": 3})
        right = content_sha256({"a": 3, "b": {"x": 2, "y": 1}})
        self.assertEqual(left, right)

    def test_content_sha256_rejects_non_mapping(self) -> None:
        with self.assertRaises(SnapshotValidationError):
            content_sha256(["a"])  # type: ignore[arg-type]


class EnvironmentModelTests(unittest.TestCase):
    def test_valid_environment_fields(self) -> None:
        environment = make_environment()
        self.assertEqual(environment.id, "prod")
        self.assertEqual(environment.name, "Production")
        self.assertIs(environment.tier, EnvironmentTier.PROD)
        self.assertIs(environment.protection_level, ProtectionLevel.STRICT)

    def test_environment_is_frozen(self) -> None:
        environment = make_environment()
        with self.assertRaises(FrozenInstanceError):
            environment.name = "Changed"  # type: ignore[misc]

    def test_environment_normalizes_naive_utc(self) -> None:
        environment = make_environment(created_at=datetime(2026, 1, 1, 12, 0))
        self.assertEqual(environment.created_at.tzinfo, UTC)

    def test_environment_converts_timezone(self) -> None:
        source = datetime(2026, 1, 1, 14, 0, tzinfo=timezone(timedelta(hours=2)))
        environment = make_environment(created_at=source)
        self.assertEqual(environment.created_at, T0)

    def test_environment_to_dict(self) -> None:
        data = make_environment().to_dict()
        self.assertEqual(data["tier"], "prod")
        self.assertEqual(data["protection_level"], "strict")
        self.assertEqual(data["created_at"], "2026-01-01T12:00:00.000000+00:00")

    def test_environment_rejects_blank_name(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            make_environment(name="   ")

    def test_environment_rejects_non_string_name(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            make_environment(name=123)

    def test_environment_rejects_long_name(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            make_environment(name="x" * 129)

    def test_environment_rejects_long_description(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            make_environment(description="x" * 1025)

    def test_environment_rejects_bad_tier(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            make_environment(tier="qa")

    def test_environment_rejects_bad_protection(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            make_environment(protection_level="locked")

    def test_environment_rejects_self_parent(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            make_environment(parent_id="prod")

    def test_environment_rejects_invalid_parent(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            make_environment(parent_id="Bad Parent")

    def test_environment_accepts_parent(self) -> None:
        environment = make_environment(parent_id="staging")
        self.assertEqual(environment.parent_id, "staging")

    def test_environment_created_at_must_be_datetime(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            make_environment(created_at="2026-01-01")


class EnvVariableModelTests(unittest.TestCase):
    def test_variable_fields_and_hash(self) -> None:
        variable = make_variable()
        self.assertEqual(variable.key, "DATABASE_URL")
        self.assertEqual(len(variable.value_hash), 64)
        self.assertFalse(variable.needs_reentry)

    def test_variable_is_frozen(self) -> None:
        variable = make_variable()
        with self.assertRaises(FrozenInstanceError):
            variable.value = "changed"  # type: ignore[misc]

    def test_secret_repr_masks_value(self) -> None:
        variable = make_variable(value="super-secret", secret=True)
        rendered = repr(variable)
        self.assertNotIn("super-secret", rendered)
        self.assertIn(SECRET_PLACEHOLDER, rendered)

    def test_secret_str_masks_value(self) -> None:
        variable = make_variable(value="super-secret", secret=True)
        self.assertNotIn("super-secret", str(variable))

    def test_plain_repr_shows_value(self) -> None:
        variable = make_variable(value="visible")
        self.assertIn("visible", repr(variable))

    def test_secret_export_masks_value_and_keeps_hash(self) -> None:
        variable = make_variable(value="super-secret", secret=True)
        exported = variable.to_dict()
        self.assertEqual(exported["value"], SECRET_PLACEHOLDER)
        self.assertEqual(exported["value_hash"], variable.value_hash)

    def test_plain_export_shows_value(self) -> None:
        exported = make_variable(value="visible").to_dict()
        self.assertEqual(exported["value"], "visible")

    def test_variable_rejects_non_string_value(self) -> None:
        with self.assertRaises(VariableValidationError):
            make_variable(value=123)

    def test_variable_rejects_nul_value(self) -> None:
        with self.assertRaises(VariableValidationError):
            make_variable(value="a\x00b")

    def test_variable_rejects_too_long_value(self) -> None:
        with self.assertRaises(VariableValidationError):
            make_variable(value="x" * 8193)

    def test_variable_rejects_non_boolean_secret(self) -> None:
        with self.assertRaises(VariableValidationError):
            make_variable(secret="yes")

    def test_variable_rejects_blank_updater(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            make_variable(updated_by="  ")

    def test_variable_rejects_mismatched_value_hash(self) -> None:
        with self.assertRaises(VariableValidationError):
            make_variable(value_hash="b" * 64)

    def test_variable_accepts_matching_value_hash(self) -> None:
        base = make_variable(value="known")
        variable = make_variable(value="known", value_hash=base.value_hash)
        self.assertEqual(variable.value_hash, base.value_hash)

    def test_secret_placeholder_requires_reentry(self) -> None:
        base = make_variable(value="secret", secret=True)
        variable = EnvVariable(
            key="API_TOKEN",
            value=SECRET_PLACEHOLDER,
            secret=True,
            updated_at=T0,
            updated_by="importer",
            value_hash=base.value_hash,
        )
        self.assertTrue(variable.needs_reentry)
        self.assertEqual(variable.value_hash, base.value_hash)

    def test_reentry_secret_requires_hash(self) -> None:
        with self.assertRaises(VariableValidationError):
            EnvVariable(
                key="API_TOKEN",
                value="",
                secret=True,
                updated_at=T0,
                updated_by="importer",
                needs_reentry=True,
            )

    def test_reentry_secret_rejects_plain_value(self) -> None:
        with self.assertRaises(VariableValidationError):
            EnvVariable(
                key="API_TOKEN",
                value="actual-secret",
                secret=True,
                updated_at=T0,
                updated_by="importer",
                needs_reentry=True,
                value_hash="a" * 64,
            )


class SnapshotModelTests(unittest.TestCase):
    def test_snapshot_hash_matches_canonical_content(self) -> None:
        snapshot = make_snapshot()
        self.assertEqual(snapshot.content_hash, content_sha256(snapshot.content))

    def test_snapshot_key_order_independent(self) -> None:
        first = make_snapshot(content={"b": 2, "a": 1})
        second = make_snapshot(content={"a": 1, "b": 2})
        self.assertEqual(first.content_hash, second.content_hash)

    def test_snapshot_is_frozen(self) -> None:
        snapshot = make_snapshot()
        with self.assertRaises(FrozenInstanceError):
            snapshot.version = "v2"  # type: ignore[misc]

    def test_snapshot_content_is_deeply_frozen(self) -> None:
        snapshot = make_snapshot(content={"nested": {"items": [1, 2]}})
        with self.assertRaises(TypeError):
            snapshot.content["x"] = 1  # type: ignore[index]

    def test_snapshot_content_rejects_nan(self) -> None:
        with self.assertRaises(SnapshotValidationError):
            make_snapshot(content={"value": float("nan")})

    def test_snapshot_content_rejects_non_string_key(self) -> None:
        with self.assertRaises(SnapshotValidationError):
            make_snapshot(content={1: "value"})

    def test_snapshot_content_rejects_non_json_value(self) -> None:
        with self.assertRaises(SnapshotValidationError):
            make_snapshot(content={"value": object()})

    def test_snapshot_rejects_mismatched_hash(self) -> None:
        with self.assertRaises(SnapshotValidationError):
            make_snapshot(content_hash="a" * 64)

    def test_snapshot_accepts_matching_hash(self) -> None:
        base = make_snapshot()
        same = make_snapshot(content_hash=base.content_hash)
        self.assertEqual(same.content_hash, base.content_hash)

    def test_snapshot_to_dict_round_trips_content(self) -> None:
        snapshot = make_snapshot(content={"nodes": [{"id": "n1"}]})
        data = snapshot.to_dict()
        self.assertEqual(data["content"], {"nodes": [{"id": "n1"}]})
        self.assertEqual(thaw_json(snapshot.content), data["content"])

    def test_snapshot_rejects_blank_workflow_id(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            make_snapshot(workflow_id="  ")

    def test_snapshot_rejects_blank_version(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            make_snapshot(version="")

    def test_snapshot_rejects_bad_source_environment(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            make_snapshot(source_environment="Bad")


class PromotionAndDeploymentModelTests(unittest.TestCase):
    def _promotion(self, **overrides: object) -> Promotion:
        values: dict[str, object] = {
            "id": "prm-1",
            "workflow_id": "wf-1",
            "from_env": "staging",
            "to_env": "prod",
            "snapshot_hash": "a" * 64,
            "requested_by": "alice",
            "created_at": T0,
        }
        values.update(overrides)
        return Promotion(**values)  # type: ignore[arg-type]

    def test_promotion_defaults_pending(self) -> None:
        promotion = self._promotion()
        self.assertIs(promotion.status, PromotionStatus.PENDING)
        self.assertEqual(promotion.updated_at, T0)

    def test_promotion_rejects_same_environments(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            self._promotion(from_env="prod", to_env="prod")

    def test_promotion_rejects_bad_snapshot_hash(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            self._promotion(snapshot_hash="not-a-hash")

    def test_promotion_rejects_bad_status(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            self._promotion(status="cancelled")

    def test_promotion_rejects_bad_force(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            self._promotion(force="yes")

    def test_promotion_normalizes_naive_timestamps(self) -> None:
        promotion = self._promotion(approved_at=datetime(2026, 1, 2, 0, 0))
        self.assertEqual(promotion.approved_at.tzinfo, UTC)

    def test_promotion_to_dict_uses_iso_timestamps(self) -> None:
        data = self._promotion().to_dict()
        self.assertEqual(data["status"], "pending")
        self.assertIsNone(data["approved_at"])

    def test_deployment_record_fields(self) -> None:
        record = DeploymentRecord(
            environment="prod",
            workflow_id="wf-1",
            snapshot_hash="a" * 64,
            deployed_at=T0,
            deployed_by="bob",
            previous_hash="b" * 64,
        )
        self.assertIs(record.action, DeployAction.DEPLOY)
        self.assertEqual(record.previous_hash, "b" * 64)

    def test_deployment_record_rejects_bad_environment(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            DeploymentRecord("Prod", "wf-1", "a" * 64, T0, "bob")

    def test_deployment_record_rejects_bad_previous_hash(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            DeploymentRecord("prod", "wf-1", "a" * 64, T0, "bob", previous_hash="bad")

    def test_deployment_record_rejects_bad_action(self) -> None:
        with self.assertRaises(EnvironmentValidationError):
            DeploymentRecord("prod", "wf-1", "a" * 64, T0, "bob", action="destroy")

    def test_deployment_record_to_dict(self) -> None:
        record = DeploymentRecord("prod", "wf-1", "a" * 64, T0, "bob", action="rollback")
        data = record.to_dict()
        self.assertEqual(data["action"], "rollback")
        self.assertIsNone(data["promotion_id"])


if __name__ == "__main__":
    unittest.main()
