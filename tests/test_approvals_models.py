"""Unit tests for FlowForge approval models and policy evaluation."""

from __future__ import annotations

import unittest
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone

from flowforge.approvals import (
    REDACTED_VALUE,
    ApprovalAuditEvent,
    ApprovalPage,
    ApprovalPolicy,
    ApprovalPolicyKind,
    ApprovalRequest,
    ApprovalState,
    ApprovalStats,
    AuditEventType,
    Decision,
    EscalationRecord,
    ReminderRecord,
    Verdict,
    approvals_needed,
    evaluate_outcome,
    sanitize_payload_summary,
    thaw_payload_summary,
)
from flowforge.approvals.errors import ApprovalValidationError

UTC = timezone.utc
T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
T1 = T0 + timedelta(hours=2)


def make_request(**overrides: object) -> ApprovalRequest:
    values: dict[str, object] = {
        "request_id": "req-1",
        "run_id": "run-1",
        "workflow_id": "wf-1",
        "node_id": "approval-1",
        "tenant_id": "tenant-1",
        "title": "Approve deployment",
        "description": "Production deployment approval",
        "payload_summary": {"environment": "prod", "version": "1.2.3"},
        "requester": "alice",
        "approver_users": ("bob", "carol"),
        "approver_groups": (),
        "policy": ApprovalPolicy.any_one(),
        "created_at": T0,
        "expires_at": T1,
    }
    values.update(overrides)
    return ApprovalRequest(**values)  # type: ignore[arg-type]


def make_decision(
    approver: str,
    verdict: Verdict | str,
    *,
    at: datetime = T0,
) -> Decision:
    return Decision(approver=approver, verdict=verdict, decided_at=at)


class PolicyTests(unittest.TestCase):
    def test_policy_factories_and_labels(self) -> None:
        self.assertEqual(ApprovalPolicy.any_one().label, "ANY_ONE")
        self.assertEqual(ApprovalPolicy.all().label, "ALL")
        self.assertEqual(ApprovalPolicy.majority().label, "MAJORITY")
        self.assertEqual(ApprovalPolicy.of_quorum(2).label, "QUORUM(2)")

    def test_policy_coerces_string_and_enum_kinds(self) -> None:
        self.assertEqual(
            ApprovalPolicy("ANY_ONE"),
            ApprovalPolicy(ApprovalPolicyKind.ANY_ONE),
        )
        self.assertEqual(ApprovalPolicy("all"), ApprovalPolicy.all())
        self.assertEqual(ApprovalPolicy("majority"), ApprovalPolicy.majority())

    def test_policy_quorum_string_is_parsed(self) -> None:
        policy = ApprovalPolicy.of_quorum(2)
        request = make_request(policy="QUORUM(2)", approver_users=("bob", "carol", "dave"))
        self.assertEqual(request.policy, policy)
        self.assertEqual(request.policy.quorum, 2)

    def test_quorum_requires_positive_integer(self) -> None:
        for value in (None, 0, -1, True, "2"):
            with self.subTest(value=value):
                with self.assertRaises(ApprovalValidationError):
                    ApprovalPolicy(ApprovalPolicyKind.QUORUM, quorum=value)  # type: ignore[arg-type]

    def test_non_quorum_policy_rejects_quorum_value(self) -> None:
        for kind in (ApprovalPolicyKind.ANY_ONE, ApprovalPolicyKind.ALL, ApprovalPolicyKind.MAJORITY):
            with self.subTest(kind=kind):
                with self.assertRaises(ApprovalValidationError):
                    ApprovalPolicy(kind, quorum=1)

    def test_approvals_needed_for_every_policy(self) -> None:
        self.assertEqual(ApprovalPolicy.any_one().approvals_needed(5), 1)
        self.assertEqual(ApprovalPolicy.all().approvals_needed(5), 5)
        self.assertEqual(ApprovalPolicy.majority().approvals_needed(5), 3)
        self.assertEqual(ApprovalPolicy.majority().approvals_needed(4), 3)
        self.assertEqual(ApprovalPolicy.of_quorum(2).approvals_needed(5), 2)

    def test_policy_serialization(self) -> None:
        self.assertEqual(
            ApprovalPolicy.of_quorum(3).to_dict(),
            {"kind": "quorum", "quorum": 3},
        )
        self.assertEqual(
            ApprovalPolicy.all().to_dict(),
            {"kind": "all", "quorum": None},
        )

    def test_policy_rejects_unknown_kind(self) -> None:
        with self.assertRaises(ApprovalValidationError):
            ApprovalPolicy("unanimous")  # type: ignore[arg-type]


class RequestValidationTests(unittest.TestCase):
    def test_valid_request_normalizes_utc_and_defaults(self) -> None:
        naive = datetime(2026, 1, 1, 12, 0)
        request = make_request(created_at=naive, expires_at=naive + timedelta(hours=1))
        self.assertEqual(request.created_at.tzinfo, UTC)
        self.assertEqual(request.state, ApprovalState.PENDING)
        self.assertEqual(request.version, 1)
        self.assertEqual(request.decisions, ())

    def test_expiry_must_be_after_creation(self) -> None:
        with self.assertRaises(ApprovalValidationError):
            make_request(expires_at=T0)
        with self.assertRaises(ApprovalValidationError):
            make_request(expires_at=T0 - timedelta(seconds=1))

    def test_requires_nonempty_approvers(self) -> None:
        with self.assertRaises(ApprovalValidationError):
            make_request(approver_users=(), approver_groups=())
        with self.assertRaises(ApprovalValidationError):
            make_request(approver_users="bob", approver_groups=())

    def test_approver_identifiers_are_deduplicated_and_frozen(self) -> None:
        request = make_request(approver_users=["bob", "bob", "carol"])
        self.assertEqual(request.approver_users, ("bob", "carol"))

    def test_separation_of_duties_rejects_requester_as_sole_user(self) -> None:
        with self.assertRaises(ApprovalValidationError):
            make_request(requester="alice", approver_users=("alice",))

    def test_separation_of_duties_allows_requester_with_other_approver(self) -> None:
        request = make_request(requester="alice", approver_users=("alice", "bob"))
        self.assertTrue(request.separation_of_duties)

    def test_separation_of_duties_can_be_disabled_explicitly(self) -> None:
        request = make_request(
            requester="alice",
            approver_users=("alice",),
            separation_of_duties=False,
        )
        self.assertEqual(request.approver_users, ("alice",))

    def test_separation_of_duties_allows_requester_when_group_also_approves(self) -> None:
        request = make_request(
            requester="alice",
            approver_users=("alice",),
            approver_groups=("finance",),
        )
        self.assertEqual(request.approver_groups, ("finance",))

    def test_quorum_cannot_exceed_user_approvers_without_groups(self) -> None:
        with self.assertRaises(ApprovalValidationError):
            make_request(
                approver_users=("bob",),
                policy=ApprovalPolicy.of_quorum(2),
            )

    def test_quorum_may_exceed_named_users_when_groups_are_present(self) -> None:
        request = make_request(
            approver_users=("bob",),
            approver_groups=("finance",),
            policy=ApprovalPolicy.of_quorum(3),
        )
        self.assertEqual(request.approvals_needed, 3)

    def test_identifiers_reject_control_characters(self) -> None:
        for value in ("", " ", "bad\x00id", "bad\nid"):
            with self.subTest(value=value):
                with self.assertRaises(ApprovalValidationError):
                    make_request(request_id=value)

    def test_title_and_description_length_limits(self) -> None:
        with self.assertRaises(ApprovalValidationError):
            make_request(title="x" * 201)
        with self.assertRaises(ApprovalValidationError):
            make_request(description="x" * 2_001)
        request = make_request(description="line one\nline two")
        self.assertIn("\n", request.description)

    def test_idempotency_key_and_version_validation(self) -> None:
        with self.assertRaises(ApprovalValidationError):
            make_request(idempotency_key="k" * 256)
        with self.assertRaises(ApprovalValidationError):
            make_request(version=0)
        with self.assertRaises(ApprovalValidationError):
            make_request(version=True)

    def test_state_and_verdict_accept_case_insensitive_strings(self) -> None:
        request = make_request(state="APPROVED")
        decision = Decision(approver="bob", verdict="APPROVE", decided_at=T0)
        self.assertEqual(request.state, ApprovalState.APPROVED)
        self.assertEqual(decision.verdict, Verdict.APPROVE)

    def test_payload_summary_alias_and_default(self) -> None:
        request = make_request(payload_summary={"kind": "deploy"})
        self.assertEqual(request.payload, request.payload_summary)
        self.assertEqual(request.payload_summary["kind"], "deploy")

    def test_request_rejects_non_boolean_separation_of_duties(self) -> None:
        with self.assertRaises(ApprovalValidationError):
            make_request(separation_of_duties=1)

    def test_decisions_accept_iterable_of_decisions(self) -> None:
        decision = make_decision("bob", Verdict.APPROVE)
        request = make_request(decisions=[decision])
        self.assertEqual(request.decisions, (decision,))

    def test_decisions_reject_non_decision_values(self) -> None:
        with self.assertRaises(ApprovalValidationError):
            make_request(decisions=["bad"])
        with self.assertRaises(ApprovalValidationError):
            make_request(decisions="bad")


class PayloadAndDecisionTests(unittest.TestCase):
    def test_payload_summary_redacts_sensitive_keys(self) -> None:
        request = make_request(
            payload_summary={
                "password": "hunter2",
                "nested": {"api_key": "key-123", "environment": "prod"},
                "authorization": "Bearer abc",
            }
        )
        self.assertEqual(request.payload_summary["password"], REDACTED_VALUE)
        self.assertEqual(request.payload_summary["authorization"], REDACTED_VALUE)
        nested = request.payload_summary["nested"]
        self.assertEqual(nested["api_key"], REDACTED_VALUE)  # type: ignore[index]
        self.assertEqual(nested["environment"], "prod")  # type: ignore[index]
        self.assertNotIn("hunter2", repr(request))
        self.assertNotIn("key-123", repr(request))

    def test_payload_summary_is_deeply_immutable_and_thaws(self) -> None:
        source = {"nested": {"items": [1, 2]}}
        request = make_request(payload_summary=source)
        source["nested"]["items"].append(3)  # type: ignore[index]
        self.assertEqual(thaw_payload_summary(request.payload_summary)["nested"]["items"], [1, 2])
        with self.assertRaises(TypeError):
            request.payload_summary["new"] = "value"  # type: ignore[index]

    def test_payload_summary_limits_items_depth_and_string_length(self) -> None:
        with self.assertRaises(ApprovalValidationError):
            make_request(payload_summary={f"key-{index}": index for index in range(70)})
        with self.assertRaises(ApprovalValidationError):
            make_request(payload_summary={"a": {"b": {"c": {"d": {"e": 1}}}}})
        with self.assertRaises(ApprovalValidationError):
            make_request(payload_summary={"value": "x" * 513})

    def test_payload_summary_limits_serialized_bytes(self) -> None:
        with self.assertRaises(ApprovalValidationError):
            make_request(payload_summary={f"k{index}": "x" * 512 for index in range(9)})

    def test_payload_summary_rejects_non_json_and_non_finite_values(self) -> None:
        with self.assertRaises(ApprovalValidationError):
            sanitize_payload_summary(["not", "a", "mapping"])  # type: ignore[arg-type]
        with self.assertRaises(ApprovalValidationError):
            sanitize_payload_summary({"value": object()})
        with self.assertRaises(ApprovalValidationError):
            sanitize_payload_summary({"value": float("nan")})

    def test_payload_summary_detects_circular_references(self) -> None:
        circular: dict[str, object] = {}
        circular["self"] = circular
        with self.assertRaises(ApprovalValidationError):
            sanitize_payload_summary(circular)

    def test_decision_validates_and_normalizes_fields(self) -> None:
        decision = Decision(
            approver="bob",
            verdict="APPROVE",
            decided_at=datetime(2026, 1, 1, 12, 0),
            comment="looks good",
            channel="email",
        )
        self.assertEqual(decision.verdict, Verdict.APPROVE)
        self.assertEqual(decision.decided_at.tzinfo, UTC)
        self.assertEqual(decision.comment, "looks good")
        self.assertEqual(decision.channel, "email")

    def test_decision_rejects_long_comment_and_invalid_channel(self) -> None:
        with self.assertRaises(ApprovalValidationError):
            Decision(approver="bob", verdict=Verdict.APPROVE, decided_at=T0, comment="x" * 1_001)
        with self.assertRaises(ApprovalValidationError):
            Decision(approver="bob", verdict=Verdict.APPROVE, decided_at=T0, channel="")

    def test_decision_rejects_unknown_verdict(self) -> None:
        with self.assertRaises(ApprovalValidationError):
            Decision(approver="bob", verdict="maybe", decided_at=T0)  # type: ignore[arg-type]

    def test_decision_serialization(self) -> None:
        decision = make_decision("bob", Verdict.APPROVE)
        payload = decision.to_dict()
        self.assertEqual(payload["verdict"], "approve")
        self.assertEqual(payload["channel"], "api")


class PolicyEvaluationTests(unittest.TestCase):
    def test_any_one_approves_on_first_approval(self) -> None:
        request = make_request(
            policy=ApprovalPolicy.any_one(),
            decisions=(make_decision("bob", Verdict.APPROVE),),
        )
        self.assertEqual(request.evaluate_outcome(), ApprovalState.APPROVED)
        self.assertTrue(request.is_decided)

    def test_any_one_waits_until_all_reject(self) -> None:
        one_reject = make_request(
            policy=ApprovalPolicy.any_one(),
            decisions=(make_decision("bob", Verdict.REJECT),),
        )
        self.assertIsNone(one_reject.evaluate_outcome())
        all_reject = make_request(
            policy=ApprovalPolicy.any_one(),
            decisions=(
                make_decision("bob", Verdict.REJECT),
                make_decision("carol", Verdict.REJECT),
            ),
        )
        self.assertEqual(all_reject.evaluate_outcome(), ApprovalState.REJECTED)

    def test_all_approves_only_when_everyone_approves(self) -> None:
        request = make_request(
            policy=ApprovalPolicy.all(),
            decisions=(
                make_decision("bob", Verdict.APPROVE),
                make_decision("carol", Verdict.APPROVE),
            ),
        )
        self.assertEqual(request.evaluate_outcome(), ApprovalState.APPROVED)

    def test_all_reject_short_circuits_immediately(self) -> None:
        request = make_request(
            policy=ApprovalPolicy.all(),
            approver_users=("bob", "carol", "dave"),
            decisions=(make_decision("bob", Verdict.REJECT),),
        )
        self.assertEqual(request.evaluate_outcome(), ApprovalState.REJECTED)
        self.assertTrue(request.is_decided)

    def test_all_abstain_pending_then_rejected_when_all_decided(self) -> None:
        pending = make_request(
            policy=ApprovalPolicy.all(),
            decisions=(make_decision("bob", Verdict.ABSTAIN),),
        )
        self.assertIsNone(pending.evaluate_outcome())
        rejected = make_request(
            policy=ApprovalPolicy.all(),
            decisions=(
                make_decision("bob", Verdict.ABSTAIN),
                make_decision("carol", Verdict.APPROVE),
            ),
        )
        self.assertEqual(rejected.evaluate_outcome(), ApprovalState.REJECTED)

    def test_majority_odd_population(self) -> None:
        pending = make_request(
            policy=ApprovalPolicy.majority(),
            approver_users=("bob", "carol", "dave"),
            decisions=(make_decision("bob", Verdict.APPROVE),),
        )
        self.assertIsNone(pending.evaluate_outcome())
        approved = make_request(
            policy=ApprovalPolicy.majority(),
            approver_users=("bob", "carol", "dave"),
            decisions=(
                make_decision("bob", Verdict.APPROVE),
                make_decision("carol", Verdict.APPROVE),
            ),
        )
        self.assertEqual(approved.evaluate_outcome(), ApprovalState.APPROVED)

    def test_majority_even_population_requires_strict_majority(self) -> None:
        pending = make_request(
            policy=ApprovalPolicy.majority(),
            approver_users=("bob", "carol", "dave", "erin"),
            decisions=(
                make_decision("bob", Verdict.APPROVE),
                make_decision("carol", Verdict.APPROVE),
            ),
        )
        self.assertIsNone(pending.evaluate_outcome())
        approved = make_request(
            policy=ApprovalPolicy.majority(),
            approver_users=("bob", "carol", "dave", "erin"),
            decisions=(
                make_decision("bob", Verdict.APPROVE),
                make_decision("carol", Verdict.APPROVE),
                make_decision("dave", Verdict.APPROVE),
            ),
        )
        self.assertEqual(approved.evaluate_outcome(), ApprovalState.APPROVED)

    def test_majority_abstentions_do_not_lower_threshold(self) -> None:
        pending = make_request(
            policy=ApprovalPolicy.majority(),
            approver_users=("bob", "carol", "dave"),
            decisions=(
                make_decision("bob", Verdict.APPROVE),
                make_decision("carol", Verdict.ABSTAIN),
            ),
        )
        self.assertIsNone(pending.evaluate_outcome())
        rejected = make_request(
            policy=ApprovalPolicy.majority(),
            approver_users=("bob", "carol", "dave"),
            decisions=(
                make_decision("bob", Verdict.APPROVE),
                make_decision("carol", Verdict.ABSTAIN),
                make_decision("dave", Verdict.REJECT),
            ),
        )
        self.assertEqual(rejected.evaluate_outcome(), ApprovalState.REJECTED)

    def test_majority_rejects_when_threshold_becomes_impossible(self) -> None:
        request = make_request(
            policy=ApprovalPolicy.majority(),
            approver_users=("bob", "carol", "dave"),
            decisions=(
                make_decision("bob", Verdict.REJECT),
                make_decision("carol", Verdict.REJECT),
            ),
        )
        self.assertEqual(request.evaluate_outcome(), ApprovalState.REJECTED)

    def test_quorum_approves_and_rejects_when_impossible(self) -> None:
        approved = make_request(
            policy=ApprovalPolicy.of_quorum(3),
            approver_users=("bob", "carol", "dave", "erin"),
            decisions=(
                make_decision("bob", Verdict.APPROVE),
                make_decision("carol", Verdict.APPROVE),
                make_decision("dave", Verdict.APPROVE),
            ),
        )
        self.assertEqual(approved.evaluate_outcome(), ApprovalState.APPROVED)
        rejected = make_request(
            policy=ApprovalPolicy.of_quorum(3),
            approver_users=("bob", "carol", "dave", "erin"),
            decisions=(
                make_decision("bob", Verdict.REJECT),
                make_decision("carol", Verdict.REJECT),
                make_decision("dave", Verdict.APPROVE),
            ),
        )
        self.assertEqual(rejected.evaluate_outcome(), ApprovalState.REJECTED)

    def test_quorum_pending_when_remaining_decisions_can_reach_threshold(self) -> None:
        request = make_request(
            policy=ApprovalPolicy.of_quorum(2),
            approver_users=("bob", "carol", "dave", "erin"),
            decisions=(
                make_decision("bob", Verdict.REJECT),
                make_decision("carol", Verdict.ABSTAIN),
            ),
        )
        self.assertIsNone(request.evaluate_outcome())

    def test_quorum_with_groups_does_not_reject_before_group_can_finish(self) -> None:
        request = make_request(
            policy=ApprovalPolicy.of_quorum(3),
            approver_users=("bob",),
            approver_groups=("finance",),
            decisions=(
                make_decision("bob", Verdict.ABSTAIN),
                make_decision("carol", Verdict.ABSTAIN),
            ),
        )
        self.assertIsNone(request.evaluate_outcome())

    def test_latest_decision_per_approver_wins(self) -> None:
        request = make_request(
            policy=ApprovalPolicy.all(),
            decisions=(
                make_decision("bob", Verdict.REJECT),
                make_decision("bob", Verdict.APPROVE),
                make_decision("carol", Verdict.APPROVE),
            ),
        )
        self.assertEqual(request.evaluate_outcome(), ApprovalState.APPROVED)
        self.assertEqual(request.approval_count, 2)
        self.assertEqual(request.rejection_count, 0)

    def test_count_helpers_and_approvals_needed(self) -> None:
        request = make_request(
            policy=ApprovalPolicy.majority(),
            approver_users=("bob", "carol", "dave"),
            decisions=(
                make_decision("bob", Verdict.APPROVE),
                make_decision("carol", Verdict.ABSTAIN),
            ),
        )
        self.assertEqual(request.approvals_needed, 2)
        self.assertEqual(request.approval_count, 1)
        self.assertEqual(request.abstention_count, 1)
        self.assertEqual(approvals_needed(request), 2)
        self.assertEqual(evaluate_outcome(request), request.evaluate_outcome())

    def test_terminal_and_open_state_helpers(self) -> None:
        approved = make_request(state=ApprovalState.APPROVED)
        escalated = make_request(state=ApprovalState.ESCALATED)
        self.assertTrue(approved.is_terminal)
        self.assertFalse(approved.is_open)
        self.assertFalse(escalated.is_terminal)
        self.assertTrue(escalated.is_open)

    def test_effective_groups_include_escalations(self) -> None:
        request = make_request(
            approver_groups=("finance",),
            escalated_to_groups=("executives", "finance"),
        )
        self.assertEqual(request.effective_groups, ("finance", "executives"))

    def test_policy_type_alias_matches_enum(self) -> None:
        self.assertIs(ApprovalPolicyKind.QUORUM, ApprovalPolicyKind("quorum"))


class RecordsAuditAndResultTests(unittest.TestCase):
    def test_reminder_record_validation(self) -> None:
        record = ReminderRecord(reminded_at=T0, scheduled_for=T0, reminder_number=1)
        self.assertEqual(record.reminder_number, 1)
        with self.assertRaises(ApprovalValidationError):
            ReminderRecord(reminded_at=T0, scheduled_for=T0, reminder_number=0)

    def test_escalation_record_validation(self) -> None:
        record = EscalationRecord(
            escalated_at=T0,
            groups=("managers", "managers"),
            escalation_number=1,
        )
        self.assertEqual(record.groups, ("managers",))
        with self.assertRaises(ApprovalValidationError):
            EscalationRecord(escalated_at=T0, groups=(), escalation_number=1)

    def test_audit_event_redacts_details_and_serializes(self) -> None:
        event = ApprovalAuditEvent(
            event_type=AuditEventType.ESCALATED,
            request_id="req-1",
            occurred_at=T0,
            state=ApprovalState.ESCALATED,
            version=2,
            actor="system",
            details={"groups": ["executives"], "token": "secret-token"},
        )
        self.assertEqual(event.details["token"], REDACTED_VALUE)
        self.assertNotIn("secret-token", str(event.to_dict()))
        self.assertEqual(event.to_dict()["event_type"], "escalated")
        self.assertEqual(event.metadata, event.details)

    def test_stats_model_fills_missing_state_counts(self) -> None:
        stats = ApprovalStats(
            total=2,
            counts_by_state={ApprovalState.PENDING: 2},
            median_decision_latency_seconds=12.5,
        )
        self.assertEqual(stats.counts[ApprovalState.PENDING], 2)
        self.assertEqual(stats.counts[ApprovalState.APPROVED], 0)
        self.assertEqual(stats.to_dict()["median_decision_latency_seconds"], 12.5)
        self.assertEqual(stats.median_decision_latency, timedelta(seconds=12.5))

    def test_stats_and_page_reject_invalid_numeric_types(self) -> None:
        with self.assertRaises(ApprovalValidationError):
            ApprovalStats(total=1, counts_by_state={}, median_decision_latency_seconds=-1)
        with self.assertRaises(ApprovalValidationError):
            ApprovalPage(items=(), total="2", offset=0, limit=1)  # type: ignore[arg-type]

    def test_page_model_pagination_helpers(self) -> None:
        request = make_request()
        page = ApprovalPage(items=(request,), total=3, offset=0, limit=1)
        self.assertTrue(page.has_more)
        self.assertEqual(page.next_offset, 1)
        final_page = ApprovalPage(items=(request,), total=2, offset=1, limit=1)
        self.assertFalse(final_page.has_more)
        self.assertIsNone(final_page.next_offset)

    def test_models_are_frozen(self) -> None:
        request = make_request()
        with self.assertRaises(FrozenInstanceError):
            request.title = "changed"  # type: ignore[misc]
        decision = make_decision("bob", Verdict.APPROVE)
        with self.assertRaises(FrozenInstanceError):
            decision.comment = "changed"  # type: ignore[misc]


if __name__ == "__main__":
    unittest.main()
