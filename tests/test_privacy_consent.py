"""Standard-library tests for privacy consent records and receipts."""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta, timezone

from flowforge.privacy import (
    ConsentAction,
    ConsentEvent,
    ConsentManager,
    ConsentReceipt,
    ConsentState,
    ConsentValidationError,
    LawfulBasis,
    PrivacySerializationError,
    PrivacyValidationError,
    Purpose,
    UnknownPurposeError,
)

UTC = timezone.utc
T0 = datetime(2026, 2, 3, 10, 0, tzinfo=UTC)
SUBJECT = "subject-001"


class FakeClock:
    def __init__(self, now: datetime = T0) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def purpose(
    purpose_id: str = "marketing",
    *,
    required: bool = False,
    basis: LawfulBasis = LawfulBasis.CONSENT,
) -> Purpose:
    return Purpose(
        id=purpose_id,
        description=f"Fake purpose {purpose_id}",
        lawful_basis=basis,
        required=required,
    )


def make_manager(*purposes: Purpose) -> ConsentManager:
    return ConsentManager(purposes, clock=FakeClock())


class PurposeTests(unittest.TestCase):
    def test_purpose_valid_fields(self) -> None:
        item = purpose("analytics", required=True, basis=LawfulBasis.LEGITIMATE_INTERESTS)
        self.assertEqual(item.id, "analytics")
        self.assertTrue(item.required)
        self.assertIs(item.lawful_basis, LawfulBasis.LEGITIMATE_INTERESTS)

    def test_purpose_coerces_lawful_basis_string(self) -> None:
        item = Purpose("marketing", "Fake", "contract")  # type: ignore[arg-type]
        self.assertIs(item.lawful_basis, LawfulBasis.CONTRACT)

    def test_purpose_rejects_invalid_lawful_basis(self) -> None:
        with self.assertRaises(ConsentValidationError):
            Purpose("marketing", "Fake", "unknown")  # type: ignore[arg-type]

    def test_purpose_rejects_empty_id_or_description(self) -> None:
        with self.assertRaises(ConsentValidationError):
            Purpose("", "Fake", LawfulBasis.CONSENT)
        with self.assertRaises(ConsentValidationError):
            Purpose("marketing", "   ", LawfulBasis.CONSENT)

    def test_purpose_rejects_non_bool_required(self) -> None:
        with self.assertRaises(ConsentValidationError):
            Purpose("marketing", "Fake", LawfulBasis.CONSENT, required="yes")  # type: ignore[arg-type]

    def test_purpose_to_dict_from_dict_roundtrip(self) -> None:
        item = purpose("marketing", required=True)
        self.assertEqual(Purpose.from_dict(item.to_dict()), item)

    def test_purpose_from_dict_missing_or_invalid(self) -> None:
        with self.assertRaises(PrivacySerializationError):
            Purpose.from_dict({"id": "marketing"})
        with self.assertRaises(PrivacySerializationError):
            Purpose.from_dict({"id": "x", "description": "d", "lawful_basis": "bad"})
        with self.assertRaises(PrivacySerializationError):
            Purpose.from_dict(["marketing"])  # type: ignore[arg-type]


class ConsentManagerSetupTests(unittest.TestCase):
    def test_manager_registers_purposes_in_order(self) -> None:
        manager = make_manager(purpose("a"), purpose("b"))
        self.assertEqual([item.id for item in manager.purposes], ["a", "b"])

    def test_manager_accepts_single_purpose(self) -> None:
        manager = ConsentManager(purpose("a"), clock=FakeClock())
        self.assertEqual([item.id for item in manager.purposes], ["a"])

    def test_manager_register_purpose_and_duplicate(self) -> None:
        manager = make_manager()
        manager.register_purpose(purpose("a"))
        with self.assertRaises(ConsentValidationError) as captured:
            manager.register_purpose(purpose("a"))
        self.assertEqual(captured.exception.details["reason"], "duplicate_purpose")

    def test_manager_register_purpose_rejects_non_purpose(self) -> None:
        manager = make_manager()
        with self.assertRaises(ConsentValidationError):
            manager.register_purpose("a")  # type: ignore[arg-type]

    def test_manager_get_purpose_unknown_raises(self) -> None:
        manager = make_manager(purpose("a"))
        with self.assertRaises(UnknownPurposeError) as captured:
            manager.get_purpose("b")
        self.assertEqual(captured.exception.purpose_id, "b")

    def test_manager_rejects_non_callable_clock(self) -> None:
        with self.assertRaises(ConsentValidationError):
            ConsentManager(clock="clock")  # type: ignore[arg-type]


class ConsentGrantWithdrawTests(unittest.TestCase):
    def test_grant_records_timestamp_and_source(self) -> None:
        manager = make_manager(purpose("marketing"))
        event = manager.grant(SUBJECT, "marketing")
        self.assertEqual(event.subject_id, SUBJECT)
        self.assertEqual(event.purpose_id, "marketing")
        self.assertIs(event.action, ConsentAction.GRANT)
        self.assertTrue(event.granted)
        self.assertEqual(event.at, T0)
        self.assertEqual(event.source, "api")

    def test_grant_custom_source_and_explicit_time(self) -> None:
        manager = make_manager(purpose("marketing"))
        explicit = T0 - timedelta(days=2)
        event = manager.grant(SUBJECT, "marketing", source="web-form", at=explicit)
        self.assertEqual(event.source, "web-form")
        self.assertEqual(event.at, explicit)

    def test_grant_naive_time_assumed_utc(self) -> None:
        manager = make_manager(purpose("marketing"))
        event = manager.grant(SUBJECT, "marketing", at=T0.replace(tzinfo=None))
        self.assertEqual(event.at.tzinfo, UTC)

    def test_withdraw_records_event_and_keeps_history(self) -> None:
        clock = FakeClock(T0)
        manager = ConsentManager([purpose("marketing")], clock=clock)
        grant = manager.grant(SUBJECT, "marketing", source="web")
        clock.now = T0 + timedelta(days=1)
        withdraw = manager.withdraw(SUBJECT, "marketing", source="support")
        self.assertIs(withdraw.action, ConsentAction.WITHDRAW)
        self.assertFalse(withdraw.granted)
        self.assertEqual(manager.history(SUBJECT), (grant, withdraw))
        self.assertEqual(len(manager.history()), 2)

    def test_current_state_defaults_to_not_granted(self) -> None:
        manager = make_manager(purpose("marketing", required=True))
        state = manager.current_state(SUBJECT, "marketing")
        self.assertIsInstance(state, ConsentState)
        self.assertFalse(state.granted)
        self.assertIsNone(state.updated_at)
        self.assertIsNone(state.source)
        self.assertTrue(state.required)
        self.assertIs(state.lawful_basis, LawfulBasis.CONSENT)
        self.assertEqual(state.description, "Fake purpose marketing")

    def test_current_state_after_grant_and_withdraw(self) -> None:
        manager = make_manager(purpose("marketing"))
        manager.grant(SUBJECT, "marketing", source="web")
        state = manager.current_state(SUBJECT, "marketing")
        self.assertTrue(state.granted)
        self.assertEqual(state.updated_at, T0)
        self.assertEqual(state.source, "web")
        manager.withdraw(SUBJECT, "marketing", source="support")
        state = manager.current_state(SUBJECT, "marketing")
        self.assertFalse(state.granted)
        self.assertEqual(state.source, "support")

    def test_current_states_returns_all_purposes(self) -> None:
        manager = make_manager(purpose("a"), purpose("b"))
        manager.grant(SUBJECT, "a")
        states = manager.current_states(SUBJECT)
        self.assertEqual([state.purpose_id for state in states], ["a", "b"])
        self.assertEqual([state.granted for state in states], [True, False])

    def test_regrant_after_withdraw(self) -> None:
        manager = make_manager(purpose("marketing"))
        manager.grant(SUBJECT, "marketing")
        manager.withdraw(SUBJECT, "marketing")
        manager.grant(SUBJECT, "marketing")
        self.assertTrue(manager.has_consent(SUBJECT, "marketing"))
        self.assertEqual(len(manager.history(SUBJECT, "marketing")), 3)

    def test_grant_and_withdraw_validate_inputs(self) -> None:
        manager = make_manager(purpose("marketing"))
        with self.assertRaises(ConsentValidationError):
            manager.grant("", "marketing")
        with self.assertRaises(ConsentValidationError):
            manager.grant(SUBJECT, "marketing", source="")
        with self.assertRaises(ConsentValidationError):
            manager.grant(SUBJECT, "marketing", at="now")  # type: ignore[arg-type]
        with self.assertRaises(UnknownPurposeError):
            manager.grant(SUBJECT, "unknown")
        with self.assertRaises(UnknownPurposeError):
            manager.withdraw(SUBJECT, "unknown")

    def test_history_filters_by_subject_and_purpose(self) -> None:
        manager = make_manager(purpose("a"), purpose("b"))
        first = manager.grant("s1", "a")
        second = manager.grant("s1", "b")
        third = manager.grant("s2", "a")
        self.assertEqual(manager.history(subject_id="s1"), (first, second))
        self.assertEqual(manager.history(purpose_id="a"), (first, third))
        self.assertEqual(manager.history(subject_id="s1", purpose_id="b"), (second,))
        self.assertEqual(manager.history(subject_id="missing"), ())

    def test_history_sorts_chronologically(self) -> None:
        manager = make_manager(purpose("a"))
        later = manager.grant(SUBJECT, "a", at=T0 + timedelta(days=2))
        earlier = manager.grant(SUBJECT, "a", at=T0)
        self.assertEqual(manager.history(SUBJECT), (earlier, later))

    def test_history_validates_filters(self) -> None:
        manager = make_manager(purpose("a"))
        with self.assertRaises(ConsentValidationError):
            manager.history(subject_id="")
        with self.assertRaises(UnknownPurposeError):
            manager.history(purpose_id="unknown")

    def test_consent_event_to_dict_from_dict_roundtrip(self) -> None:
        manager = make_manager(purpose("a"))
        event = manager.grant(SUBJECT, "a", source="web")
        payload = event.to_dict()
        self.assertEqual(payload["action"], "grant")
        self.assertTrue(payload["granted"])
        self.assertEqual(ConsentEvent.from_dict(payload), event)

    def test_consent_event_from_dict_accepts_granted_flag(self) -> None:
        payload = {
            "subject_id": SUBJECT,
            "purpose_id": "a",
            "granted": False,
            "at": "2026-02-03T10:00:00.000000+00:00",
            "source": "api",
        }
        event = ConsentEvent.from_dict(payload)
        self.assertIs(event.action, ConsentAction.WITHDRAW)

    def test_consent_event_from_dict_validation(self) -> None:
        with self.assertRaises(PrivacySerializationError):
            ConsentEvent.from_dict({"subject_id": SUBJECT})
        with self.assertRaises(PrivacySerializationError):
            ConsentEvent.from_dict(
                {
                    "subject_id": SUBJECT,
                    "purpose_id": "a",
                    "action": "bad",
                    "at": "2026-02-03T10:00:00+00:00",
                    "source": "api",
                }
            )

    def test_consent_event_rejects_empty_source(self) -> None:
        with self.assertRaises(ConsentValidationError):
            ConsentEvent(SUBJECT, "a", ConsentAction.GRANT, T0, "")


class HasConsentTests(unittest.TestCase):
    def test_has_consent_single_purpose(self) -> None:
        manager = make_manager(purpose("marketing"))
        self.assertFalse(manager.has_consent(SUBJECT, "marketing"))
        manager.grant(SUBJECT, "marketing")
        self.assertTrue(manager.has_consent(SUBJECT, "marketing"))
        manager.withdraw(SUBJECT, "marketing")
        self.assertFalse(manager.has_consent(SUBJECT, "marketing"))

    def test_has_consent_unknown_subject_is_false(self) -> None:
        manager = make_manager(purpose("marketing"))
        self.assertFalse(manager.has_consent("unknown", "marketing"))

    def test_has_consent_unknown_purpose_raises(self) -> None:
        manager = make_manager(purpose("marketing"))
        with self.assertRaises(UnknownPurposeError):
            manager.has_consent(SUBJECT, "unknown")

    def test_has_consent_defaults_to_required_purposes(self) -> None:
        manager = make_manager(
            purpose("required-a", required=True),
            purpose("required-b", required=True),
            purpose("optional-c"),
        )
        self.assertFalse(manager.has_consent(SUBJECT))
        manager.grant(SUBJECT, "required-a")
        self.assertFalse(manager.has_consent(SUBJECT))
        manager.grant(SUBJECT, "required-b")
        self.assertTrue(manager.has_consent(SUBJECT))

    def test_has_consent_include_optional(self) -> None:
        manager = make_manager(
            purpose("required-a", required=True),
            purpose("optional-c"),
        )
        manager.grant(SUBJECT, "required-a")
        self.assertTrue(manager.has_consent(SUBJECT))
        self.assertFalse(manager.has_consent(SUBJECT, include_optional=True))
        manager.grant(SUBJECT, "optional-c")
        self.assertTrue(manager.has_consent(SUBJECT, include_optional=True))

    def test_has_consent_no_required_purposes_is_true(self) -> None:
        manager = make_manager(purpose("optional"))
        self.assertTrue(manager.has_consent(SUBJECT))
        self.assertFalse(manager.has_consent(SUBJECT, include_optional=True))

    def test_has_consent_validates_inputs(self) -> None:
        manager = make_manager(purpose("a"))
        with self.assertRaises(ConsentValidationError):
            manager.has_consent("")
        with self.assertRaises(ConsentValidationError):
            manager.has_consent(SUBJECT, include_optional="yes")  # type: ignore[arg-type]


class ConsentReceiptAndStateTests(unittest.TestCase):
    def test_export_receipt_contains_states_and_history(self) -> None:
        manager = make_manager(purpose("a", required=True), purpose("b"))
        grant = manager.grant(SUBJECT, "a", source="web")
        withdraw = manager.withdraw(SUBJECT, "a", source="support")
        receipt = manager.export_receipt(SUBJECT)
        self.assertIsInstance(receipt, ConsentReceipt)
        self.assertEqual(receipt.subject_id, SUBJECT)
        self.assertEqual(receipt.generated_at, T0)
        self.assertTrue(receipt.id)
        self.assertEqual([state.purpose_id for state in receipt.states], ["a", "b"])
        self.assertFalse(receipt.states[0].granted)
        self.assertEqual(receipt.history, (grant, withdraw))
        self.assertEqual(receipt.current_states, receipt.states)

    def test_receipt_to_dict_is_json_serializable(self) -> None:
        manager = make_manager(purpose("a"))
        manager.grant(SUBJECT, "a")
        receipt = manager.export_receipt(SUBJECT)
        payload = json.loads(json.dumps(receipt.to_dict()))
        self.assertEqual(payload["subject_id"], SUBJECT)
        self.assertEqual(payload["purposes"][0]["purpose_id"], "a")
        self.assertTrue(payload["purposes"][0]["granted"])
        self.assertEqual(len(payload["history"]), 1)
        self.assertEqual(json.loads(receipt.to_json()), receipt.to_dict())

    def test_receipt_for_unknown_subject_is_empty_but_valid(self) -> None:
        manager = make_manager(purpose("a"))
        receipt = manager.export_receipt("never-seen")
        self.assertEqual(receipt.history, ())
        self.assertFalse(receipt.states[0].granted)

    def test_export_state_roundtrip(self) -> None:
        manager = make_manager(purpose("a", required=True), purpose("b"))
        manager.grant(SUBJECT, "a", source="web")
        manager.withdraw(SUBJECT, "a", source="support")
        manager.grant("s2", "b", source="api")
        state = manager.export_state()
        restored = ConsentManager()
        restored.import_state(json.loads(json.dumps(state)))
        self.assertEqual([item.id for item in restored.purposes], ["a", "b"])
        self.assertEqual(restored.history(), manager.history())
        self.assertFalse(restored.has_consent(SUBJECT, "a"))
        self.assertTrue(restored.has_consent("s2", "b"))
        self.assertEqual(restored.export_state(), state)

    def test_import_state_accepts_json_string(self) -> None:
        manager = make_manager(purpose("a"))
        manager.grant(SUBJECT, "a")
        payload = json.dumps(manager.export_state())
        restored = ConsentManager()
        restored.import_state(payload)
        self.assertTrue(restored.has_consent(SUBJECT, "a"))

    def test_import_state_invalid_json_raises(self) -> None:
        manager = ConsentManager()
        with self.assertRaises(PrivacySerializationError):
            manager.import_state("{not json")
        with self.assertRaises(PrivacySerializationError):
            manager.import_state([])  # type: ignore[arg-type]

    def test_import_state_rejects_duplicate_purposes(self) -> None:
        state = {
            "purposes": [
                purpose("a").to_dict(),
                purpose("a").to_dict(),
            ],
            "history": [],
        }
        manager = ConsentManager()
        with self.assertRaises(PrivacySerializationError):
            manager.import_state(state)

    def test_import_state_rejects_unknown_event_purpose(self) -> None:
        state = {
            "purposes": [purpose("a").to_dict()],
            "history": [
                {
                    "subject_id": SUBJECT,
                    "purpose_id": "missing",
                    "action": "grant",
                    "at": "2026-02-03T10:00:00+00:00",
                    "source": "api",
                }
            ],
        }
        manager = ConsentManager()
        with self.assertRaises(PrivacySerializationError):
            manager.import_state(state)

    def test_import_state_is_atomic_on_failure(self) -> None:
        manager = make_manager(purpose("a"))
        manager.grant(SUBJECT, "a")
        before = manager.export_state()
        bad_state = {
            "purposes": [purpose("b").to_dict()],
            "history": [{"subject_id": SUBJECT}],
        }
        with self.assertRaises(PrivacySerializationError):
            manager.import_state(bad_state)
        self.assertEqual(manager.export_state(), before)
        self.assertTrue(manager.has_consent(SUBJECT, "a"))

    def test_import_state_validates_list_fields(self) -> None:
        manager = ConsentManager()
        with self.assertRaises(PrivacySerializationError):
            manager.import_state({"purposes": "not-a-list", "history": []})
        with self.assertRaises(PrivacySerializationError):
            manager.import_state({"purposes": [], "history": "not-a-list"})

    def test_consent_state_to_dict(self) -> None:
        manager = make_manager(purpose("a"))
        state = manager.current_state(SUBJECT, "a")
        payload = state.to_dict()
        self.assertEqual(payload["subject_id"], SUBJECT)
        self.assertEqual(payload["purpose_id"], "a")
        self.assertFalse(payload["granted"])
        self.assertIsNone(payload["updated_at"])
        self.assertEqual(payload["lawful_basis"], "consent")

    def test_consent_receipt_validates_fields(self) -> None:
        with self.assertRaises(ConsentValidationError):
            ConsentReceipt("", SUBJECT, T0, (), ())
        with self.assertRaises(PrivacyValidationError):
            ConsentReceipt("r1", SUBJECT, "now", (), ())  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
