"""Standard-library tests for subject export, erasure, and certificates."""

from __future__ import annotations

import hashlib
import json
import unittest
from dataclasses import FrozenInstanceError
from datetime import datetime, timezone

from flowforge.privacy import (
    CertificateNotFoundError,
    DuplicateSourceError,
    ErasureBlockedError,
    ErasureCertificate,
    ErasureMode,
    ErasurePlan,
    ErasurePlanAction,
    ErasureStatus,
    PrivacyExportError,
    PrivacySerializationError,
    PrivacyValidationError,
    SourceErasureOutcome,
    SubjectDataRegistry,
    UnknownCategoryError,
    UnknownSourceError,
    UnknownSubjectError,
)

UTC = timezone.utc
T0 = datetime(2026, 1, 1, 9, 30, tzinfo=UTC)
SUBJECT = "subject-001"


class FakeClock:
    def __init__(self, now: datetime = T0) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def canonical_digest(value: object) -> str:
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class RegistrySetupMixin:
    def make_registry(self) -> SubjectDataRegistry:
        return SubjectDataRegistry(clock=FakeClock())


class RegistryRegistrationTests(RegistrySetupMixin, unittest.TestCase):
    def test_register_source_returns_datasource(self) -> None:
        registry = self.make_registry()
        source = registry.register_source(
            "crm",
            "customer",
            lambda subject: [{"email": "fake.user@example.com"}],
            lambda subject: None,
        )
        self.assertEqual(source.name, "crm")
        self.assertEqual(source.category, "customer")
        self.assertFalse(source.legal_hold)
        self.assertEqual(registry.source_names, ("crm",))

    def test_register_source_rejects_duplicate_name(self) -> None:
        registry = self.make_registry()
        registry.register_source("crm", "customer", lambda s: [], lambda s: None)
        with self.assertRaises(DuplicateSourceError) as captured:
            registry.register_source("crm", "customer", lambda s: [], lambda s: None)
        self.assertEqual(captured.exception.source, "crm")

    def test_register_source_rejects_empty_name_and_category(self) -> None:
        registry = self.make_registry()
        with self.assertRaises(PrivacyValidationError):
            registry.register_source("", "customer", lambda s: [], lambda s: None)
        with self.assertRaises(PrivacyValidationError):
            registry.register_source("crm", "", lambda s: [], lambda s: None)

    def test_register_source_rejects_non_callables(self) -> None:
        registry = self.make_registry()
        with self.assertRaises(PrivacyValidationError):
            registry.register_source("crm", "customer", None, lambda s: None)  # type: ignore[arg-type]
        with self.assertRaises(PrivacyValidationError):
            registry.register_source("crm", "customer", lambda s: [], None)  # type: ignore[arg-type]
        with self.assertRaises(PrivacyValidationError):
            registry.register_source(
                "crm", "customer", lambda s: [], lambda s: None, "bad"  # type: ignore[arg-type]
            )

    def test_register_source_rejects_non_bool_legal_hold(self) -> None:
        registry = self.make_registry()
        with self.assertRaises(PrivacyValidationError):
            registry.register_source(
                "crm", "customer", lambda s: [], lambda s: None, legal_hold="yes"  # type: ignore[arg-type]
            )

    def test_register_source_enforces_allowed_categories(self) -> None:
        registry = SubjectDataRegistry(allowed_categories=["customer"])
        with self.assertRaises(UnknownCategoryError) as captured:
            registry.register_source("crm", "billing", lambda s: [], lambda s: None)
        self.assertEqual(captured.exception.category, "billing")

    def test_get_source_and_unknown_source(self) -> None:
        registry = self.make_registry()
        source = registry.register_source("crm", "customer", lambda s: [], lambda s: None)
        self.assertIs(registry.get_source("crm"), source)
        with self.assertRaises(UnknownSourceError):
            registry.get_source("missing")

    def test_set_legal_hold_toggles_flag(self) -> None:
        registry = self.make_registry()
        registry.register_source("crm", "customer", lambda s: [], lambda s: None)
        updated = registry.set_legal_hold("crm", True)
        self.assertTrue(updated.legal_hold)
        self.assertTrue(registry.get_source("crm").legal_hold)
        self.assertFalse(registry.set_legal_hold("crm", False).legal_hold)

    def test_set_legal_hold_validates_inputs(self) -> None:
        registry = self.make_registry()
        registry.register_source("crm", "customer", lambda s: [], lambda s: None)
        with self.assertRaises(PrivacyValidationError):
            registry.set_legal_hold("crm", "yes")  # type: ignore[arg-type]
        with self.assertRaises(UnknownSourceError):
            registry.set_legal_hold("missing", True)

    def test_datasource_is_frozen(self) -> None:
        registry = self.make_registry()
        source = registry.register_source("crm", "customer", lambda s: [], lambda s: None)
        with self.assertRaises(FrozenInstanceError):
            source.legal_hold = True  # type: ignore[misc]


class SubjectExportTests(RegistrySetupMixin, unittest.TestCase):
    def test_export_aggregates_all_sources(self) -> None:
        registry = self.make_registry()
        registry.register_source(
            "crm",
            "customer",
            lambda subject: [{"subject": subject, "email": "fake.user@example.com"}],
            lambda subject: None,
        )
        registry.register_source(
            "billing",
            "billing",
            lambda subject: [{"invoice": "INV-1"}, {"invoice": "INV-2"}],
            lambda subject: None,
        )
        bundle = registry.export_subject(SUBJECT)
        self.assertEqual(bundle.subject_id, SUBJECT)
        self.assertFalse(bundle.dry_run)
        self.assertEqual(bundle.total_records, 3)
        self.assertEqual([source.source for source in bundle.sources], ["crm", "billing"])
        self.assertEqual(bundle.sources[0].data[0]["subject"], SUBJECT)
        self.assertEqual(bundle.sources[1].record_count, 2)

    def test_export_manifest_entries_and_digests(self) -> None:
        registry = self.make_registry()
        payload = {"email": "fake.user@example.com", "id": "record-1"}
        registry.register_source("crm", "customer", lambda subject: payload, lambda subject: None)
        bundle = registry.export_subject(SUBJECT)
        entry = bundle.manifest[0]
        self.assertEqual(entry.source, "crm")
        self.assertEqual(entry.category, "customer")
        self.assertEqual(entry.record_count, 1)
        self.assertEqual(entry.exported_at, T0)
        self.assertEqual(entry.sha256, canonical_digest(payload))
        self.assertEqual(bundle.sources[0].sha256, entry.sha256)

    def test_export_digest_is_key_order_independent(self) -> None:
        registry = self.make_registry()
        first = {"a": 1, "b": 2}
        second = {"b": 2, "a": 1}
        registry.register_source("s1", "cat", lambda subject: first, lambda subject: None)
        registry.register_source("s2", "cat", lambda subject: second, lambda subject: None)
        bundle = registry.export_subject(SUBJECT)
        self.assertEqual(bundle.manifest[0].sha256, bundle.manifest[1].sha256)

    def test_export_counts_none_and_sequence(self) -> None:
        registry = self.make_registry()
        registry.register_source("empty", "cat", lambda subject: None, lambda subject: None)
        registry.register_source("list", "cat", lambda subject: [1, 2, 3], lambda subject: None)
        bundle = registry.export_subject(SUBJECT)
        self.assertEqual(bundle.manifest[0].record_count, 0)
        self.assertEqual(bundle.manifest[0].sha256, canonical_digest(None))
        self.assertEqual(bundle.manifest[1].record_count, 3)

    def test_export_manifest_preserves_registration_order(self) -> None:
        registry = self.make_registry()
        registry.register_source("z", "cat", lambda s: [1], lambda s: None)
        registry.register_source("a", "cat", lambda s: [2], lambda s: None)
        bundle = registry.export_subject(SUBJECT)
        self.assertEqual([entry.source for entry in bundle.manifest], ["z", "a"])

    def test_export_bundle_is_json_serializable(self) -> None:
        registry = self.make_registry()
        registry.register_source(
            "crm", "customer", lambda s: [{"email": "fake.user@example.com"}], lambda s: None
        )
        bundle = registry.export_subject(SUBJECT)
        payload = json.loads(json.dumps(bundle.to_dict()))
        self.assertEqual(payload["subject_id"], SUBJECT)
        self.assertEqual(payload["manifest"][0]["source"], "crm")
        self.assertIn("sha256", payload["manifest"][0])
        self.assertIn("exported_at", payload["manifest"][0])
        self.assertEqual(json.loads(bundle.to_json()), bundle.to_dict())

    def test_export_dry_run_returns_counts_without_data(self) -> None:
        registry = self.make_registry()
        registry.register_source(
            "crm", "customer", lambda s: [{"email": "fake.user@example.com"}], lambda s: None
        )
        bundle = registry.export_subject(SUBJECT, dry_run=True)
        self.assertTrue(bundle.dry_run)
        self.assertEqual(bundle.total_records, 1)
        self.assertIsNone(bundle.sources[0].data)
        self.assertEqual(bundle.sources[0].record_count, 1)
        self.assertIsNotNone(bundle.manifest[0].sha256)
        self.assertTrue(bundle.sources[0].dry_run)

    def test_export_dry_run_still_calls_exporter_for_counts(self) -> None:
        calls: list[str] = []
        registry = self.make_registry()

        def exporter(subject: str) -> list[str]:
            calls.append(subject)
            return ["row-1", "row-2"]

        registry.register_source("crm", "customer", exporter, lambda s: None)
        bundle = registry.export_subject(SUBJECT, dry_run=True)
        self.assertEqual(calls, [SUBJECT])
        self.assertEqual(bundle.total_records, 2)
        self.assertIsNone(bundle.sources[0].data)

    def test_export_exporter_failure_raises_structured_error(self) -> None:
        registry = self.make_registry()

        def failing_exporter(subject: str) -> list[dict[str, str]]:
            raise RuntimeError("source offline")

        registry.register_source("crm", "customer", failing_exporter, lambda s: None)
        with self.assertRaises(PrivacyExportError) as captured:
            registry.export_subject(SUBJECT)
        error = captured.exception
        self.assertEqual(error.subject_id, SUBJECT)
        self.assertEqual(error.source, "crm")
        self.assertEqual(error.reason, "exporter_failed")
        self.assertEqual(error.error_type, "RuntimeError")
        self.assertEqual(error.details["source"], "crm")

    def test_export_non_json_serializable_data_raises(self) -> None:
        registry = self.make_registry()
        registry.register_source("crm", "customer", lambda s: [object()], lambda s: None)
        with self.assertRaises(PrivacyExportError) as captured:
            registry.export_subject(SUBJECT)
        self.assertEqual(captured.exception.reason, "not_json_serializable")
        self.assertEqual(captured.exception.source, "crm")

    def test_export_unknown_subject_with_no_records(self) -> None:
        registry = self.make_registry()
        registry.register_source("crm", "customer", lambda s: [], lambda s: None)
        with self.assertRaises(UnknownSubjectError) as captured:
            registry.export_subject(SUBJECT)
        self.assertEqual(captured.exception.subject_id, SUBJECT)

    def test_export_with_no_registered_sources(self) -> None:
        registry = self.make_registry()
        with self.assertRaises(UnknownSubjectError):
            registry.export_subject(SUBJECT)

    def test_export_ignores_legal_hold_for_reads(self) -> None:
        registry = self.make_registry()
        registry.register_source(
            "crm", "customer", lambda s: [{"id": 1}], lambda s: None, legal_hold=True
        )
        bundle = registry.export_subject(SUBJECT)
        self.assertEqual(bundle.total_records, 1)

    def test_export_validates_subject_and_dry_run_flag(self) -> None:
        registry = self.make_registry()
        registry.register_source("crm", "customer", lambda s: [1], lambda s: None)
        with self.assertRaises(PrivacyValidationError):
            registry.export_subject("")
        with self.assertRaises(PrivacyValidationError):
            registry.export_subject(SUBJECT, dry_run="yes")  # type: ignore[arg-type]

    def test_export_uses_injected_clock(self) -> None:
        clock = FakeClock(datetime(2026, 5, 6, 7, 8, tzinfo=UTC))
        registry = SubjectDataRegistry(clock=clock)
        registry.register_source("crm", "customer", lambda s: [1], lambda s: None)
        bundle = registry.export_subject(SUBJECT)
        self.assertEqual(bundle.exported_at, clock.now)
        self.assertEqual(bundle.manifest[0].exported_at, clock.now)


class SubjectErasureTests(RegistrySetupMixin, unittest.TestCase):
    def test_delete_mode_calls_erasers_and_certifies(self) -> None:
        erased: list[str] = []
        registry = self.make_registry()
        registry.register_source(
            "crm", "customer", lambda s: [1], lambda subject: erased.append(subject)
        )
        certificate = registry.erase_subject(SUBJECT, ErasureMode.DELETE)
        self.assertIsInstance(certificate, ErasureCertificate)
        assert isinstance(certificate, ErasureCertificate)
        self.assertEqual(erased, [SUBJECT])
        self.assertEqual(certificate.subject_id, SUBJECT)
        self.assertEqual(certificate.subject, SUBJECT)
        self.assertIs(certificate.mode, ErasureMode.DELETE)
        self.assertEqual(certificate.outcomes[0].status, ErasureStatus.ERASED)
        self.assertEqual(certificate.outcomes[0].method, "eraser")
        self.assertEqual(certificate.completed_at, T0)
        self.assertTrue(certificate.succeeded)
        self.assertFalse(certificate.partial_failure)

    def test_anonymize_mode_calls_anonymizer(self) -> None:
        calls: list[str] = []
        registry = self.make_registry()
        registry.register_source(
            "crm",
            "customer",
            lambda s: [1],
            lambda s: None,
            lambda subject: calls.append(subject),
        )
        certificate = registry.erase_subject(SUBJECT, "anonymize")
        assert isinstance(certificate, ErasureCertificate)
        self.assertEqual(calls, [SUBJECT])
        self.assertIs(certificate.mode, ErasureMode.ANONYMIZE)
        self.assertEqual(certificate.outcomes[0].status, ErasureStatus.ANONYMIZED)
        self.assertEqual(certificate.outcomes[0].method, "anonymizer")

    def test_anonymize_falls_back_to_eraser_when_missing(self) -> None:
        calls: list[str] = []
        registry = self.make_registry()
        registry.register_source(
            "crm", "customer", lambda s: [1], lambda subject: calls.append(subject)
        )
        certificate = registry.erase_subject(SUBJECT, ErasureMode.ANONYMIZE)
        assert isinstance(certificate, ErasureCertificate)
        self.assertEqual(calls, [SUBJECT])
        self.assertEqual(certificate.outcomes[0].status, ErasureStatus.ANONYMIZED)
        self.assertEqual(certificate.outcomes[0].method, "fallback_eraser")

    def test_legal_hold_source_is_skipped_and_reported(self) -> None:
        calls: list[str] = []
        registry = self.make_registry()
        registry.register_source(
            "legal",
            "customer",
            lambda s: [1],
            lambda subject: calls.append(subject),
            legal_hold=True,
        )
        certificate = registry.erase_subject(SUBJECT)
        assert isinstance(certificate, ErasureCertificate)
        self.assertEqual(calls, [])
        outcome = certificate.outcomes[0]
        self.assertEqual(outcome.status, ErasureStatus.SKIPPED_LEGAL_HOLD)
        self.assertTrue(outcome.legal_hold)
        self.assertEqual(outcome.detail, "legal_hold")
        self.assertTrue(certificate.has_skips)
        self.assertEqual(certificate.skipped_sources, ("legal",))
        self.assertFalse(certificate.succeeded)

    def test_mixed_legal_hold_and_normal_sources(self) -> None:
        calls: list[str] = []
        registry = self.make_registry()
        registry.register_source(
            "legal", "customer", lambda s: [1], lambda s: calls.append("legal"), legal_hold=True
        )
        registry.register_source(
            "crm", "customer", lambda s: [1], lambda s: calls.append("crm")
        )
        certificate = registry.erase_subject(SUBJECT)
        assert isinstance(certificate, ErasureCertificate)
        self.assertEqual(calls, ["crm"])
        self.assertEqual(
            [outcome.status for outcome in certificate.outcomes],
            [ErasureStatus.SKIPPED_LEGAL_HOLD, ErasureStatus.ERASED],
        )
        self.assertFalse(certificate.partial_failure)
        self.assertTrue(certificate.has_skips)

    def test_partial_failure_continues_and_reports_errors(self) -> None:
        calls: list[str] = []
        registry = self.make_registry()

        def failing_eraser(subject: str) -> None:
            raise RuntimeError("backend down")

        registry.register_source("broken", "customer", lambda s: [1], failing_eraser)
        registry.register_source(
            "crm", "customer", lambda s: [1], lambda subject: calls.append(subject)
        )
        certificate = registry.erase_subject(SUBJECT)
        assert isinstance(certificate, ErasureCertificate)
        self.assertEqual(calls, [SUBJECT])
        self.assertTrue(certificate.has_failures)
        self.assertTrue(certificate.partial_failure)
        self.assertEqual(certificate.failed_sources, ("broken",))
        failed = certificate.outcomes[0]
        self.assertEqual(failed.status, ErasureStatus.FAILED)
        self.assertEqual(failed.error_type, "RuntimeError")
        self.assertEqual(failed.error, "backend down")
        self.assertEqual(certificate.outcomes[1].status, ErasureStatus.ERASED)

    def test_all_sources_failing_is_not_partial_failure(self) -> None:
        registry = self.make_registry()

        def failing_eraser(subject: str) -> None:
            raise OSError("disk full")

        registry.register_source("a", "cat", lambda s: [1], failing_eraser)
        registry.register_source("b", "cat", lambda s: [1], failing_eraser)
        certificate = registry.erase_subject(SUBJECT)
        assert isinstance(certificate, ErasureCertificate)
        self.assertTrue(certificate.has_failures)
        self.assertFalse(certificate.partial_failure)
        self.assertEqual(certificate.failed_sources, ("a", "b"))

    def test_dry_run_erasure_returns_plan_without_invoking_callables(self) -> None:
        calls: list[str] = []
        registry = self.make_registry()
        registry.register_source(
            "crm", "customer", lambda s: [1], lambda s: calls.append("erase")
        )
        registry.register_source(
            "billing", "billing", lambda s: [1], lambda s: calls.append("erase"), legal_hold=True
        )
        plan = registry.erase_subject(SUBJECT, dry_run=True)
        self.assertIsInstance(plan, ErasurePlan)
        assert isinstance(plan, ErasurePlan)
        self.assertEqual(calls, [])
        self.assertEqual(registry.certificates, ())
        self.assertTrue(plan.dry_run)
        self.assertEqual(plan.mode, ErasureMode.DELETE)
        self.assertEqual(
            [entry.action for entry in plan.entries],
            [ErasurePlanAction.DELETE, ErasurePlanAction.SKIP_LEGAL_HOLD],
        )
        self.assertEqual(plan.blocked_sources, ("billing",))
        self.assertEqual(plan.entries[0].callable_name, "eraser")

    def test_dry_run_anonymize_plan_reports_fallback(self) -> None:
        registry = self.make_registry()
        registry.register_source("a", "cat", lambda s: [1], lambda s: None)
        registry.register_source(
            "b", "cat", lambda s: [1], lambda s: None, lambda s: None
        )
        plan = registry.erase_subject(SUBJECT, ErasureMode.ANONYMIZE, dry_run=True)
        assert isinstance(plan, ErasurePlan)
        self.assertEqual(plan.entries[0].callable_name, "fallback_eraser")
        self.assertEqual(plan.entries[1].callable_name, "anonymizer")
        self.assertEqual(plan.entries[0].action, ErasurePlanAction.ANONYMIZE)

    def test_dry_run_plan_to_dict(self) -> None:
        registry = self.make_registry()
        registry.register_source(
            "legal", "cat", lambda s: [1], lambda s: None, legal_hold=True
        )
        plan = registry.erase_subject(SUBJECT, dry_run=True)
        assert isinstance(plan, ErasurePlan)
        payload = plan.to_dict()
        self.assertEqual(payload["subject_id"], SUBJECT)
        self.assertEqual(payload["mode"], "delete")
        self.assertTrue(payload["dry_run"])
        self.assertEqual(payload["blocked_sources"], ["legal"])
        self.assertEqual(payload["entries"][0]["action"], "skip_legal_hold")

    def test_certificate_is_stored_and_queryable(self) -> None:
        registry = self.make_registry()
        registry.register_source("crm", "customer", lambda s: [1], lambda s: None)
        certificate = registry.erase_subject(SUBJECT)
        assert isinstance(certificate, ErasureCertificate)
        self.assertIs(registry.get_certificate(certificate.id), certificate)
        self.assertEqual(registry.list_certificates(), (certificate,))
        self.assertEqual(registry.list_certificates(SUBJECT), (certificate,))
        self.assertEqual(registry.list_certificates("other"), ())
        self.assertEqual(registry.certificates, (certificate,))

    def test_unknown_certificate_raises(self) -> None:
        registry = self.make_registry()
        with self.assertRaises(CertificateNotFoundError) as captured:
            registry.get_certificate("missing")
        self.assertEqual(captured.exception.certificate_id, "missing")

    def test_raise_on_blocked_raises_with_certificate_id(self) -> None:
        registry = self.make_registry()
        registry.register_source(
            "legal", "cat", lambda s: [1], lambda s: None, legal_hold=True
        )
        with self.assertRaises(ErasureBlockedError) as captured:
            registry.erase_subject(SUBJECT, raise_on_blocked=True)
        error = captured.exception
        self.assertEqual(error.subject_id, SUBJECT)
        self.assertEqual(error.sources, ("legal",))
        self.assertEqual(error.reason, "legal_hold")
        self.assertIsNotNone(error.certificate_id)
        assert error.certificate_id is not None
        certificate = registry.get_certificate(error.certificate_id)
        self.assertEqual(certificate.outcomes[0].status, ErasureStatus.SKIPPED_LEGAL_HOLD)

    def test_raise_on_blocked_does_not_raise_for_mixed_sources(self) -> None:
        registry = self.make_registry()
        registry.register_source(
            "legal", "cat", lambda s: [1], lambda s: None, legal_hold=True
        )
        registry.register_source("crm", "cat", lambda s: [1], lambda s: None)
        certificate = registry.erase_subject(SUBJECT, raise_on_blocked=True)
        self.assertIsInstance(certificate, ErasureCertificate)

    def test_erasure_validates_mode_subject_and_flags(self) -> None:
        registry = self.make_registry()
        registry.register_source("crm", "cat", lambda s: [1], lambda s: None)
        with self.assertRaises(PrivacyValidationError):
            registry.erase_subject(SUBJECT, "purge")
        with self.assertRaises(PrivacyValidationError):
            registry.erase_subject("")
        with self.assertRaises(PrivacyValidationError):
            registry.erase_subject(SUBJECT, dry_run="yes")  # type: ignore[arg-type]
        with self.assertRaises(PrivacyValidationError):
            registry.erase_subject(SUBJECT, raise_on_blocked="yes")  # type: ignore[arg-type]

    def test_erasure_with_no_sources_returns_empty_certificate(self) -> None:
        registry = self.make_registry()
        certificate = registry.erase_subject(SUBJECT)
        assert isinstance(certificate, ErasureCertificate)
        self.assertEqual(certificate.outcomes, ())
        self.assertTrue(certificate.succeeded)

    def test_clearing_legal_hold_allows_erasure(self) -> None:
        calls: list[str] = []
        registry = self.make_registry()
        registry.register_source(
            "crm", "cat", lambda s: [1], lambda s: calls.append("erase"), legal_hold=True
        )
        registry.set_legal_hold("crm", False)
        certificate = registry.erase_subject(SUBJECT)
        assert isinstance(certificate, ErasureCertificate)
        self.assertEqual(calls, ["erase"])
        self.assertEqual(certificate.outcomes[0].status, ErasureStatus.ERASED)

    def test_certificate_to_dict_from_dict_roundtrip(self) -> None:
        registry = self.make_registry()
        registry.register_source(
            "crm", "customer", lambda s: [1], lambda s: None
        )
        certificate = registry.erase_subject(SUBJECT)
        assert isinstance(certificate, ErasureCertificate)
        payload = certificate.to_dict()
        self.assertEqual(payload["id"], certificate.id)
        self.assertEqual(payload["subject"], SUBJECT)
        self.assertEqual(payload["subject_id"], SUBJECT)
        self.assertEqual(payload["mode"], "delete")
        self.assertTrue(payload["success"])
        restored = ErasureCertificate.from_dict(payload)
        self.assertEqual(restored, certificate)

    def test_certificate_from_dict_validation(self) -> None:
        with self.assertRaises(PrivacySerializationError):
            ErasureCertificate.from_dict(["not", "mapping"])  # type: ignore[arg-type]
        with self.assertRaises(PrivacySerializationError):
            ErasureCertificate.from_dict({"id": "c1"})

    def test_source_outcome_to_dict_from_dict_roundtrip(self) -> None:
        outcome = SourceErasureOutcome(
            source="crm",
            category="customer",
            status=ErasureStatus.FAILED,
            mode=ErasureMode.DELETE,
            method="eraser",
            error="boom",
            error_type="RuntimeError",
        )
        self.assertEqual(SourceErasureOutcome.from_dict(outcome.to_dict()), outcome)
        with self.assertRaises(PrivacySerializationError):
            SourceErasureOutcome.from_dict({"source": "crm"})

    def test_restore_certificates_replaces_store(self) -> None:
        registry = self.make_registry()
        registry.register_source("crm", "cat", lambda s: [1], lambda s: None)
        first = registry.erase_subject(SUBJECT)
        assert isinstance(first, ErasureCertificate)
        other = SubjectDataRegistry(clock=FakeClock())
        other.register_source("billing", "cat", lambda s: [1], lambda s: None)
        second = other.erase_subject("subject-002")
        assert isinstance(second, ErasureCertificate)
        registry.restore_certificates([second])
        self.assertEqual(registry.certificates, (second,))
        with self.assertRaises(PrivacySerializationError):
            registry.restore_certificates([second, second])
        self.assertEqual(registry.certificates, (second,))

    def test_restore_certificates_rejects_non_certificate(self) -> None:
        registry = self.make_registry()
        with self.assertRaises(PrivacyValidationError):
            registry.restore_certificates([object()])  # type: ignore[list-item]


if __name__ == "__main__":
    unittest.main()
