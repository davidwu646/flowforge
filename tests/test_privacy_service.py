"""Standard-library tests for the PrivacyService facade and state round-trips."""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta, timezone

from flowforge.privacy import (
    PRIVACY_STATE_FORMAT,
    PRIVACY_STATE_VERSION,
    DuplicateSourceError,
    ErasureCertificate,
    ErasureMode,
    ErasurePlan,
    LawfulBasis,
    PrivacyAuditEntry,
    PrivacySerializationError,
    PrivacyService,
    PrivacyValidationError,
    Purpose,
    RedactionStrategy,
    RetentionAction,
    RetentionEngine,
    RetentionPolicy,
    SubjectDataRegistry,
    UnknownCategoryError,
    UnknownPurposeError,
    UnknownSubjectError,
)

UTC = timezone.utc
T0 = datetime(2026, 3, 4, 11, 0, tzinfo=UTC)
SUBJECT = "subject-001"
FAKE_EMAIL = "fake.user@example.com"


class FakeClock:
    def __init__(self, now: datetime = T0) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def policy(
    category: str = "customer",
    *,
    legal_hold: bool = False,
    max_age_days: int = 30,
) -> RetentionPolicy:
    return RetentionPolicy(
        category=category,
        max_age_days=max_age_days,
        action=RetentionAction.DELETE,
        legal_hold=legal_hold,
        grace_period_days=2,
        review_interval_days=14,
    )


def make_service(**kwargs: object) -> PrivacyService:
    return PrivacyService(clock=FakeClock(), **kwargs)  # type: ignore[arg-type]


def add_source(
    service: PrivacyService,
    name: str = "crm",
    category: str = "customer",
    *,
    legal_hold: bool = False,
) -> None:
    service.register_source(
        name,
        category,
        lambda subject: [{"email": FAKE_EMAIL, "subject": subject}],
        lambda subject: None,
        legal_hold=legal_hold,
    )


class ServiceSetupTests(unittest.TestCase):
    def test_service_creates_default_components(self) -> None:
        service = make_service()
        self.assertIsInstance(service.retention, RetentionEngine)
        self.assertIsInstance(service.subjects, SubjectDataRegistry)
        self.assertIs(service.redaction_strategy, RedactionStrategy.MASK)
        self.assertEqual(service.max_redaction_depth, 32)
        self.assertEqual(service.audit_trail, ())
        self.assertEqual(service.audit_entries, ())

    def test_service_accepts_injected_components(self) -> None:
        clock = FakeClock()
        retention = RetentionEngine([policy()], clock=clock)
        registry = SubjectDataRegistry(clock=clock)
        service = PrivacyService(
            retention_engine=retention,
            subject_registry=registry,
            redaction_strategy="replace",
            max_redaction_depth=5,
            clock=clock,
        )
        self.assertIs(service.retention, retention)
        self.assertIs(service.subjects, registry)
        self.assertIs(service.redaction_strategy, RedactionStrategy.REPLACE)
        self.assertEqual(service.max_redaction_depth, 5)

    def test_service_validates_configuration(self) -> None:
        with self.assertRaises(PrivacyValidationError):
            PrivacyService(redaction_strategy="bad")
        with self.assertRaises(PrivacyValidationError):
            PrivacyService(max_redaction_depth=-1)
        with self.assertRaises(PrivacyValidationError):
            PrivacyService(max_redaction_depth=True)  # type: ignore[arg-type]
        with self.assertRaises(PrivacyValidationError):
            PrivacyService(clock="clock")  # type: ignore[arg-type]

    def test_service_validates_injected_component_types(self) -> None:
        with self.assertRaises(PrivacyValidationError):
            PrivacyService(retention_engine=object())  # type: ignore[arg-type]
        with self.assertRaises(PrivacyValidationError):
            PrivacyService(subject_registry=object())  # type: ignore[arg-type]
        with self.assertRaises(PrivacyValidationError):
            PrivacyService(consent_manager=object())  # type: ignore[arg-type]


class ServiceScanAndRedactTests(unittest.TestCase):
    def test_scan_text_delegates_and_audits(self) -> None:
        service = make_service()
        findings = service.scan_text(f"mail {FAKE_EMAIL}", actor="alice")
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].category.value, "email")
        entry = service.audit_trail[-1]
        self.assertEqual(entry.operation, "scan_text")
        self.assertEqual(entry.actor, "alice")
        self.assertEqual(entry.outcome, "success")
        self.assertEqual(entry.details["findings"], 1)
        self.assertEqual(entry.details["categories"], ["email"])

    def test_scan_text_failure_is_audited(self) -> None:
        service = make_service()
        with self.assertRaises(PrivacyValidationError):
            service.scan_text(None, actor="alice")  # type: ignore[arg-type]
        entry = service.audit_trail[-1]
        self.assertEqual(entry.operation, "scan_text")
        self.assertEqual(entry.outcome, "failed")
        self.assertEqual(entry.details["error_code"], "PRIVACY_VALIDATION_ERROR")

    def test_redact_text_uses_default_strategy_and_audits(self) -> None:
        service = make_service(redaction_strategy=RedactionStrategy.REPLACE)
        result = service.redact_text(f"mail {FAKE_EMAIL}")
        self.assertEqual(result, "mail [EMAIL]")
        entry = service.audit_trail[-1]
        self.assertEqual(entry.operation, "redact_text")
        self.assertEqual(entry.details["strategy"], "replace")

    def test_redact_text_overrides_strategy_and_audits(self) -> None:
        service = make_service()
        result = service.redact_text(FAKE_EMAIL, strategy=RedactionStrategy.REMOVE)
        self.assertEqual(result, "")
        self.assertEqual(service.audit_trail[-1].details["strategy"], "remove")

    def test_redact_text_invalid_strategy_is_audited(self) -> None:
        service = make_service()
        with self.assertRaises(PrivacyValidationError):
            service.redact_text(FAKE_EMAIL, strategy="bad")
        self.assertEqual(service.audit_trail[-1].outcome, "failed")

    def test_redact_mapping_uses_service_depth_and_audits(self) -> None:
        service = make_service(
            redaction_strategy=RedactionStrategy.REPLACE,
            max_redaction_depth=1,
        )
        data = {"a": {"b": FAKE_EMAIL}, "password": "plain"}
        result = service.redact_mapping(data)
        self.assertEqual(result, {"a": {"b": "[MAX_DEPTH]"}, "password": "[REDACTED]"})
        entry = service.audit_trail[-1]
        self.assertEqual(entry.operation, "redact_mapping")
        self.assertEqual(entry.details, {"strategy": "replace", "max_depth": 1})

    def test_redact_mapping_overrides_depth_and_sensitive_keys(self) -> None:
        service = make_service(redaction_strategy=RedactionStrategy.REPLACE)
        result = service.redact_mapping(
            {"note": FAKE_EMAIL, "nested": {"deep": FAKE_EMAIL}},
            max_depth=1,
            sensitive_keys=("note",),
        )
        self.assertEqual(result, {"note": "[REDACTED]", "nested": {"deep": "[MAX_DEPTH]"}})

    def test_set_redaction_strategy_updates_and_audits(self) -> None:
        service = make_service()
        result = service.set_redaction_strategy("hash", actor="admin")
        self.assertIs(result, RedactionStrategy.HASH)
        self.assertIs(service.redaction_strategy, RedactionStrategy.HASH)
        entry = service.audit_trail[-1]
        self.assertEqual(entry.operation, "set_redaction_strategy")
        self.assertEqual(entry.details, {"previous": "mask", "strategy": "hash"})

    def test_set_redaction_strategy_invalid_is_audited(self) -> None:
        service = make_service()
        with self.assertRaises(PrivacyValidationError):
            service.set_redaction_strategy("bad")
        self.assertEqual(service.audit_trail[-1].outcome, "failed")


class ServiceRetentionAndSubjectTests(unittest.TestCase):
    def test_add_retention_policy_delegates_and_audits(self) -> None:
        service = make_service()
        added = service.add_retention_policy(policy(), actor="admin")
        self.assertEqual(service.retention.categories, ("customer",))
        self.assertIs(service.retention.get_policy("customer"), added)
        entry = service.audit_trail[-1]
        self.assertEqual(entry.operation, "add_retention_policy")
        self.assertEqual(entry.details["category"], "customer")

    def test_add_retention_policy_duplicate_is_audited(self) -> None:
        service = make_service()
        service.add_retention_policy(policy())
        with self.assertRaises(PrivacyValidationError):
            service.add_retention_policy(policy())
        self.assertEqual(service.audit_trail[-1].outcome, "failed")

    def test_add_legal_hold_policy_propagates_to_sources(self) -> None:
        service = make_service()
        add_source(service)
        service.add_retention_policy(policy(legal_hold=True))
        self.assertTrue(service.subjects.get_source("crm").legal_hold)

    def test_register_source_syncs_legal_hold_from_policy(self) -> None:
        service = make_service()
        service.add_retention_policy(policy(legal_hold=True))
        add_source(service)
        self.assertTrue(service.subjects.get_source("crm").legal_hold)
        self.assertEqual(service.audit_trail[-1].operation, "register_source")

    def test_register_source_failure_is_audited(self) -> None:
        service = make_service()
        add_source(service)
        with self.assertRaises(DuplicateSourceError):
            add_source(service)
        self.assertEqual(service.audit_trail[-1].outcome, "failed")
        self.assertEqual(service.audit_trail[-1].details["source"], "crm")

    def test_set_legal_hold_delegates_and_audits(self) -> None:
        service = make_service()
        add_source(service)
        source = service.set_legal_hold("crm", True, actor="legal")
        self.assertTrue(source.legal_hold)
        entry = service.audit_trail[-1]
        self.assertEqual(entry.operation, "set_legal_hold")
        self.assertEqual(entry.actor, "legal")
        self.assertTrue(entry.details["legal_hold"])

    def test_evaluate_retention_delegates_and_audits(self) -> None:
        service = make_service()
        service.add_retention_policy(policy(max_age_days=10))
        records = [
            ("r1", "customer", T0, "s1"),
            ("r2", "customer", T0, "s2"),
        ]
        decisions = service.evaluate_retention(records, now=T0 + timedelta(days=20))
        self.assertEqual(len(decisions), 2)
        self.assertTrue(all(decision.due for decision in decisions))
        entry = service.audit_trail[-1]
        self.assertEqual(entry.operation, "retention_evaluate")
        self.assertEqual(entry.details, {"decisions": 2, "due": 2})

    def test_evaluate_retention_unknown_category_is_audited(self) -> None:
        service = make_service()
        with self.assertRaises(UnknownCategoryError):
            service.evaluate_retention([("r1", "missing", T0, "s1")], now=T0)
        self.assertEqual(service.audit_trail[-1].outcome, "failed")

    def test_export_subject_delegates_and_audits(self) -> None:
        service = make_service()
        add_source(service)
        bundle = service.export_subject(SUBJECT, actor="dpo")
        self.assertEqual(bundle.total_records, 1)
        entry = service.audit_trail[-1]
        self.assertEqual(entry.operation, "export_subject")
        self.assertEqual(entry.subject, SUBJECT)
        self.assertEqual(entry.actor, "dpo")
        self.assertEqual(entry.details, {"dry_run": False, "sources": 1, "records": 1})

    def test_export_subject_dry_run_is_audited(self) -> None:
        service = make_service()
        add_source(service)
        bundle = service.export_subject(SUBJECT, dry_run=True)
        self.assertIsNone(bundle.sources[0].data)
        self.assertTrue(service.audit_trail[-1].details["dry_run"])

    def test_export_subject_unknown_is_audited(self) -> None:
        service = make_service()
        with self.assertRaises(UnknownSubjectError):
            service.export_subject("missing")
        entry = service.audit_trail[-1]
        self.assertEqual(entry.operation, "export_subject")
        self.assertEqual(entry.subject, "missing")
        self.assertEqual(entry.outcome, "failed")

    def test_erase_subject_success_is_audited(self) -> None:
        service = make_service()
        add_source(service)
        certificate = service.erase_subject(SUBJECT, actor="dpo")
        assert isinstance(certificate, ErasureCertificate)
        entry = service.audit_trail[-1]
        self.assertEqual(entry.operation, "erase_subject")
        self.assertEqual(entry.outcome, "success")
        self.assertEqual(entry.details["certificate_id"], certificate.id)
        self.assertEqual(entry.details["mode"], "delete")

    def test_erase_subject_legal_hold_is_audited_as_skipped(self) -> None:
        service = make_service()
        add_source(service, legal_hold=True)
        certificate = service.erase_subject(SUBJECT)
        assert isinstance(certificate, ErasureCertificate)
        entry = service.audit_trail[-1]
        self.assertEqual(entry.outcome, "skipped_legal_hold")
        self.assertEqual(entry.details["skipped"], 1)

    def test_erase_subject_partial_failure_is_audited(self) -> None:
        service = make_service()
        service.register_source(
            "broken",
            "customer",
            lambda subject: [1],
            lambda subject: (_ for _ in ()).throw(RuntimeError("boom")),
        )
        add_source(service)
        certificate = service.erase_subject(SUBJECT)
        assert isinstance(certificate, ErasureCertificate)
        self.assertTrue(certificate.partial_failure)
        entry = service.audit_trail[-1]
        self.assertEqual(entry.outcome, "partial_failure")
        self.assertEqual(entry.details["failed"], 1)

    def test_erase_subject_dry_run_is_audited_as_planned(self) -> None:
        service = make_service()
        add_source(service, legal_hold=True)
        plan = service.erase_subject(SUBJECT, dry_run=True)
        self.assertIsInstance(plan, ErasurePlan)
        entry = service.audit_trail[-1]
        self.assertEqual(entry.outcome, "planned")
        self.assertTrue(entry.details["dry_run"])
        self.assertEqual(entry.details["blocked"], 1)

    def test_erase_subject_blocked_error_is_audited(self) -> None:
        service = make_service()
        add_source(service, legal_hold=True)
        with self.assertRaises(Exception) as captured:
            service.erase_subject(SUBJECT, raise_on_blocked=True)
        self.assertEqual(captured.exception.code, "PRIVACY_ERASURE_BLOCKED")
        entry = service.audit_trail[-1]
        self.assertEqual(entry.outcome, "blocked")
        self.assertIn("certificate_id", entry.details)

    def test_erase_subject_invalid_mode_is_audited(self) -> None:
        service = make_service()
        with self.assertRaises(PrivacyValidationError):
            service.erase_subject(SUBJECT, mode="purge")
        self.assertEqual(service.audit_trail[-1].outcome, "failed")


class ServiceConsentTests(unittest.TestCase):
    def test_register_purpose_delegates_and_audits(self) -> None:
        service = make_service()
        item = Purpose("marketing", "Fake marketing purpose", LawfulBasis.CONSENT, required=True)
        service.register_purpose(item, actor="admin")
        self.assertEqual(service.consent.purposes, (item,))
        entry = service.audit_trail[-1]
        self.assertEqual(entry.operation, "register_purpose")
        self.assertEqual(entry.details, {"purpose_id": "marketing", "required": True})

    def test_register_purpose_duplicate_is_audited(self) -> None:
        service = make_service()
        item = Purpose("marketing", "Fake marketing purpose", LawfulBasis.CONSENT)
        service.register_purpose(item)
        with self.assertRaises(PrivacyValidationError):
            service.register_purpose(item)
        self.assertEqual(service.audit_trail[-1].outcome, "failed")

    def test_grant_and_withdraw_consent_are_audited(self) -> None:
        service = make_service()
        service.register_purpose(Purpose("marketing", "Fake", LawfulBasis.CONSENT))
        event = service.grant_consent(SUBJECT, "marketing", source="web", actor="alice")
        self.assertTrue(event.granted)
        self.assertEqual(service.audit_trail[-1].operation, "grant_consent")
        self.assertEqual(service.audit_trail[-1].details["source"], "web")
        service.withdraw_consent(SUBJECT, "marketing", source="support", actor="bob")
        entry = service.audit_trail[-1]
        self.assertEqual(entry.operation, "withdraw_consent")
        self.assertEqual(entry.actor, "bob")
        self.assertFalse(service.has_consent(SUBJECT, "marketing"))

    def test_grant_consent_unknown_purpose_is_audited(self) -> None:
        service = make_service()
        with self.assertRaises(UnknownPurposeError):
            service.grant_consent(SUBJECT, "missing")
        self.assertEqual(service.audit_trail[-1].outcome, "failed")

    def test_has_consent_is_audited(self) -> None:
        service = make_service()
        service.register_purpose(
            Purpose("required", "Fake", LawfulBasis.CONTRACT, required=True)
        )
        self.assertFalse(service.has_consent(SUBJECT))
        service.grant_consent(SUBJECT, "required")
        self.assertTrue(service.has_consent(SUBJECT))
        entry = service.audit_trail[-1]
        self.assertEqual(entry.operation, "has_consent")
        self.assertTrue(entry.details["granted"])

    def test_consent_receipt_is_audited(self) -> None:
        service = make_service()
        service.register_purpose(Purpose("marketing", "Fake", LawfulBasis.CONSENT))
        service.grant_consent(SUBJECT, "marketing")
        receipt = service.consent_receipt(SUBJECT, actor="dpo")
        self.assertEqual(receipt.subject_id, SUBJECT)
        entry = service.audit_trail[-1]
        self.assertEqual(entry.operation, "consent_receipt")
        self.assertEqual(entry.details, {"purposes": 1, "history": 1})


class ServiceAuditTests(unittest.TestCase):
    def test_audit_entry_has_required_fields(self) -> None:
        service = make_service()
        service.scan_text(FAKE_EMAIL)
        entry = service.audit_trail[0]
        self.assertEqual(entry.operation, "scan_text")
        self.assertIsNone(entry.subject)
        self.assertEqual(entry.actor, "system")
        self.assertEqual(entry.at, T0)
        self.assertEqual(entry.outcome, "success")

    def test_audit_trail_preserves_order(self) -> None:
        service = make_service()
        service.scan_text(FAKE_EMAIL)
        service.redact_text(FAKE_EMAIL)
        self.assertEqual(
            [entry.operation for entry in service.audit_trail],
            ["scan_text", "redact_text"],
        )

    def test_query_audit_filters_subject_and_operation(self) -> None:
        service = make_service()
        add_source(service)
        service.export_subject(SUBJECT)
        service.scan_text(FAKE_EMAIL)
        by_operation = service.query_audit(operation="export_subject")
        self.assertEqual(len(by_operation), 1)
        by_subject = service.query_audit(subject=SUBJECT)
        self.assertEqual(len(by_subject), 1)
        self.assertEqual(service.query_audit(subject="other"), ())

    def test_query_audit_validates_filters(self) -> None:
        service = make_service()
        with self.assertRaises(PrivacyValidationError):
            service.query_audit(subject="")
        with self.assertRaises(PrivacyValidationError):
            service.query_audit(operation="")

    def test_audit_entry_to_dict_from_dict_roundtrip(self) -> None:
        service = make_service()
        service.scan_text(FAKE_EMAIL, actor="alice")
        entry = service.audit_trail[0]
        payload = entry.to_dict()
        self.assertEqual(payload["operation"], "scan_text")
        self.assertEqual(payload["at"], "2026-03-04T11:00:00.000000+00:00")
        self.assertEqual(PrivacyAuditEntry.from_dict(payload), entry)

    def test_audit_entry_from_dict_validation(self) -> None:
        with self.assertRaises(PrivacySerializationError):
            PrivacyAuditEntry.from_dict({"operation": "scan_text"})
        with self.assertRaises(PrivacySerializationError):
            PrivacyAuditEntry.from_dict(
                {
                    "operation": "scan_text",
                    "outcome": "success",
                    "at": "not-a-time",
                }
            )


class ServiceStateTests(unittest.TestCase):
    def build_populated_service(self) -> PrivacyService:
        service = make_service(
            redaction_strategy=RedactionStrategy.REPLACE,
            max_redaction_depth=7,
        )
        service.add_retention_policy(policy("customer", max_age_days=45))
        service.add_retention_policy(policy("legal", legal_hold=True))
        service.register_source(
            "crm",
            "customer",
            lambda subject: [{"email": FAKE_EMAIL}],
            lambda subject: None,
        )
        service.register_source(
            "archive",
            "legal",
            lambda subject: [{"id": 1}],
            lambda subject: None,
            legal_hold=True,
        )
        service.register_purpose(
            Purpose("marketing", "Fake marketing", LawfulBasis.CONSENT, required=True)
        )
        service.grant_consent(SUBJECT, "marketing", source="web", actor="alice")
        service.withdraw_consent(SUBJECT, "marketing", source="support", actor="bob")
        service.export_subject(SUBJECT, actor="dpo")
        service.erase_subject(SUBJECT, actor="dpo")
        service.scan_text(FAKE_EMAIL, actor="alice")
        return service

    def test_export_state_contains_expected_sections(self) -> None:
        service = self.build_populated_service()
        state = service.export_state()
        self.assertEqual(state["format"], PRIVACY_STATE_FORMAT)
        self.assertEqual(state["version"], PRIVACY_STATE_VERSION)
        self.assertEqual(state["redaction_strategy"], "replace")
        self.assertEqual(state["max_redaction_depth"], 7)
        self.assertEqual(len(state["retention_policies"]), 2)
        self.assertEqual(len(state["consents"]["purposes"]), 1)
        self.assertEqual(len(state["certificates"]), 1)
        self.assertGreaterEqual(len(state["audit"]), 6)

    def test_export_state_excludes_source_data_and_callables(self) -> None:
        service = self.build_populated_service()
        state = service.export_state()
        payload = json.dumps(state)
        self.assertNotIn("sources", state)
        self.assertNotIn("exporter", payload)
        self.assertNotIn(FAKE_EMAIL, payload)
        self.assertEqual(
            set(state),
            {
                "format",
                "version",
                "redaction_strategy",
                "max_redaction_depth",
                "retention_policies",
                "consents",
                "certificates",
                "audit",
            },
        )

    def test_export_state_json_is_deterministic(self) -> None:
        service = self.build_populated_service()
        first = service.export_state_json()
        second = service.export_state_json()
        self.assertEqual(first, second)
        self.assertEqual(json.loads(first), service.export_state())

    def test_import_state_json_roundtrip(self) -> None:
        source_service = self.build_populated_service()
        exported = source_service.export_state_json()
        target = make_service()
        target.import_state_json(exported)
        self.assertEqual(target.retention.policies, source_service.retention.policies)
        self.assertEqual(target.consent.export_state(), source_service.consent.export_state())
        self.assertEqual(target.subjects.certificates, source_service.subjects.certificates)
        self.assertEqual(target.audit_trail, source_service.audit_trail)
        self.assertIs(target.redaction_strategy, RedactionStrategy.REPLACE)
        self.assertEqual(target.max_redaction_depth, 7)
        self.assertEqual(target.export_state(), source_service.export_state())

    def test_import_state_accepts_mapping(self) -> None:
        source_service = self.build_populated_service()
        state = json.loads(json.dumps(source_service.export_state()))
        target = make_service()
        target.import_state(state)
        self.assertEqual(target.export_state(), source_service.export_state())

    def test_import_state_does_not_restore_sources(self) -> None:
        source_service = self.build_populated_service()
        target = make_service()
        target.import_state(source_service.export_state())
        self.assertEqual(target.subjects.sources, ())
        self.assertEqual(len(target.subjects.certificates), 1)

    def test_import_state_restores_consent_history(self) -> None:
        source_service = self.build_populated_service()
        target = make_service()
        target.import_state(source_service.export_state())
        self.assertEqual(
            [event.action.value for event in target.consent.history(SUBJECT)],
            ["grant", "withdraw"],
        )
        self.assertFalse(target.consent.has_consent(SUBJECT, "marketing"))

    def test_import_state_restores_certificate_query(self) -> None:
        source_service = self.build_populated_service()
        certificate = source_service.subjects.certificates[0]
        target = make_service()
        target.import_state(source_service.export_state())
        self.assertEqual(target.subjects.get_certificate(certificate.id), certificate)

    def test_import_state_restores_redaction_config(self) -> None:
        source_service = self.build_populated_service()
        target = make_service(redaction_strategy=RedactionStrategy.MASK)
        target.import_state(source_service.export_state())
        self.assertEqual(target.redact_text(FAKE_EMAIL), "[EMAIL]")

    def test_import_state_invalid_json_raises(self) -> None:
        service = make_service()
        with self.assertRaises(PrivacySerializationError):
            service.import_state("{bad json")
        with self.assertRaises(PrivacySerializationError):
            service.import_state([])  # type: ignore[arg-type]

    def test_import_state_rejects_unknown_format_and_version(self) -> None:
        service = make_service()
        with self.assertRaises(PrivacySerializationError):
            service.import_state({"format": "other", "version": 1})
        with self.assertRaises(PrivacySerializationError):
            service.import_state({"format": PRIVACY_STATE_FORMAT, "version": 99})
        with self.assertRaises(PrivacySerializationError):
            service.import_state({"format": PRIVACY_STATE_FORMAT, "version": True})

    def test_import_state_rejects_invalid_sections(self) -> None:
        service = make_service()
        with self.assertRaises(PrivacySerializationError):
            service.import_state({"retention_policies": "not-a-list"})
        with self.assertRaises(PrivacySerializationError):
            service.import_state({"retention_policies": [{"category": "x"}]})
        with self.assertRaises(PrivacySerializationError):
            service.import_state({"consents": []})
        with self.assertRaises(PrivacySerializationError):
            service.import_state({"certificates": [{"id": "bad"}]})
        with self.assertRaises(PrivacySerializationError):
            service.import_state({"audit": [{"operation": "x"}]})

    def test_import_state_rejects_duplicate_policies(self) -> None:
        service = make_service()
        duplicate = policy("customer").to_dict()
        with self.assertRaises(PrivacySerializationError):
            service.import_state({"retention_policies": [duplicate, duplicate]})

    def test_import_state_is_atomic_on_failure(self) -> None:
        service = self.build_populated_service()
        before = service.export_state()
        bad_state = service.export_state()
        bad_state["audit"] = [{"operation": "broken"}]
        with self.assertRaises(PrivacySerializationError):
            service.import_state(bad_state)
        self.assertEqual(service.export_state(), before)
        self.assertEqual(len(service.subjects.certificates), 1)
        self.assertEqual(len(service.audit_trail), len(before["audit"]))

    def test_import_state_preserves_partial_failure_certificate(self) -> None:
        service = make_service()
        service.register_source(
            "broken",
            "customer",
            lambda subject: [1],
            lambda subject: (_ for _ in ()).throw(RuntimeError("boom")),
        )
        service.register_source("crm", "customer", lambda subject: [1], lambda subject: None)
        certificate = service.erase_subject(SUBJECT)
        assert isinstance(certificate, ErasureCertificate)
        self.assertTrue(certificate.partial_failure)
        target = make_service()
        target.import_state(service.export_state())
        restored = target.subjects.get_certificate(certificate.id)
        self.assertTrue(restored.partial_failure)
        self.assertEqual(restored.failed_sources, ("broken",))
        self.assertEqual(restored.outcomes[0].error, "boom")

    def test_import_state_preserves_anonymize_mode_and_legal_hold_outcomes(self) -> None:
        service = make_service()
        service.register_source("crm", "customer", lambda subject: [1], lambda subject: None)
        service.register_source(
            "legal", "customer", lambda subject: [1], lambda subject: None, legal_hold=True
        )
        certificate = service.erase_subject(SUBJECT, ErasureMode.ANONYMIZE)
        assert isinstance(certificate, ErasureCertificate)
        target = make_service()
        target.import_state(service.export_state())
        restored = target.subjects.get_certificate(certificate.id)
        self.assertIs(restored.mode, ErasureMode.ANONYMIZE)
        self.assertEqual(restored.skipped_sources, ("legal",))
        self.assertEqual(restored.outcomes[0].status.value, "anonymized")

    def test_import_state_preserves_audit_actor_and_details(self) -> None:
        service = make_service()
        service.scan_text(FAKE_EMAIL, actor="alice")
        target = make_service()
        target.import_state(service.export_state())
        self.assertEqual(target.audit_trail[0].actor, "alice")
        self.assertEqual(target.audit_trail[0].details["categories"], ["email"])

    def test_export_state_after_import_matches_original(self) -> None:
        service = self.build_populated_service()
        state = json.loads(service.export_state_json())
        target = make_service()
        target.import_state(state)
        self.assertEqual(target.export_state_json(), service.export_state_json())


if __name__ == "__main__":
    unittest.main()
