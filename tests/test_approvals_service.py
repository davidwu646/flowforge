"""Unit tests for the thread-safe in-memory approval service."""

from __future__ import annotations

import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from flowforge.approvals import (
    ApprovalAuditEvent,
    ApprovalAuthorizationError,
    ApprovalConflictError,
    ApprovalIdempotencyConflictError,
    ApprovalNotFoundError,
    ApprovalPolicy,
    ApprovalRequest,
    ApprovalService,
    ApprovalState,
    ApprovalStateError,
    ApprovalValidationError,
    ApprovalVersionConflictError,
    AuditEventType,
    DuplicateDecisionError,
    REDACTED_VALUE,
    Verdict,
)

UTC = timezone.utc
T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


class FakeClock:
    """Deterministic clock supporting both callable and now() usage."""

    def __init__(self, value: datetime = T0) -> None:
        self.value = value

    def __call__(self) -> datetime:
        return self.value

    def now(self) -> datetime:
        return self.value

    def advance(self, **kwargs: float) -> datetime:
        self.value += timedelta(**kwargs)
        return self.value


def create_request(
    service: ApprovalService,
    *,
    request_id: str = "req-1",
    tenant_id: str = "tenant-1",
    run_id: str = "run-1",
    workflow_id: str = "wf-1",
    node_id: str = "node-1",
    title: str = "Approve deployment",
    description: str = "Production approval",
    payload_summary: dict[str, object] | None = None,
    requester: str = "alice",
    approver_users: tuple[str, ...] = ("bob", "carol"),
    approver_groups: tuple[str, ...] = (),
    policy: ApprovalPolicy | str | None = None,
    expires_in: timedelta = timedelta(hours=2),
    idempotency_key: str | None = None,
    separation_of_duties: bool = True,
) -> ApprovalRequest:
    return service.create(
        request_id=request_id,
        run_id=run_id,
        workflow_id=workflow_id,
        node_id=node_id,
        tenant_id=tenant_id,
        title=title,
        description=description,
        payload_summary={"environment": "prod"} if payload_summary is None else payload_summary,
        requester=requester,
        approver_users=approver_users,
        approver_groups=approver_groups,
        policy=ApprovalPolicy.any_one() if policy is None else policy,
        expires_at=service.current_time() + expires_in,
        idempotency_key=idempotency_key,
        separation_of_duties=separation_of_duties,
    )


class CreateAndIdempotencyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.service = ApprovalService(clock=self.clock)

    def test_create_returns_pending_version_one_snapshot(self) -> None:
        request = create_request(self.service)
        self.assertEqual(request.state, ApprovalState.PENDING)
        self.assertEqual(request.version, 1)
        self.assertEqual(request.decisions, ())
        self.assertEqual(self.service.get(request.request_id), request)

    def test_create_generates_request_id_when_omitted(self) -> None:
        request = self.service.create(
            run_id="run-1",
            workflow_id="wf-1",
            node_id="node-1",
            title="Generated id",
            requester="alice",
            approver_users=("bob",),
            expires_at=T0 + timedelta(hours=1),
        )
        self.assertTrue(request.request_id.startswith("apr_"))
        self.assertEqual(len(self.service), 1)

    def test_create_accepts_an_approval_request_model(self) -> None:
        request = ApprovalRequest(
            request_id="model-req",
            run_id="run-1",
            workflow_id="wf-1",
            node_id="node-1",
            tenant_id="tenant-1",
            title="Model request",
            requester="alice",
            approver_users=("bob",),
            created_at=T0,
            expires_at=T0 + timedelta(hours=1),
        )
        stored = self.service.create(request)
        self.assertEqual(stored, request)

    def test_create_idempotent_same_key_returns_existing(self) -> None:
        first = create_request(self.service, idempotency_key="key-1")
        replay = create_request(
            self.service,
            request_id="different-id",
            idempotency_key="key-1",
        )
        self.assertEqual(replay.request_id, first.request_id)
        self.assertEqual(len(self.service), 1)

    def test_create_idempotent_emits_created_once(self) -> None:
        events: list[ApprovalAuditEvent] = []
        self.service.add_audit_listener(events.append)
        create_request(self.service, idempotency_key="key-1")
        create_request(self.service, idempotency_key="key-1")
        self.assertEqual([event.event_type for event in events], [AuditEventType.CREATED])

    def test_create_idempotency_conflict_on_changed_data(self) -> None:
        create_request(self.service, idempotency_key="key-1")
        with self.assertRaises(ApprovalIdempotencyConflictError):
            create_request(
                self.service,
                title="Different title",
                idempotency_key="key-1",
            )

    def test_create_duplicate_request_id_conflicts(self) -> None:
        create_request(self.service, request_id="req-1", idempotency_key="key-1")
        with self.assertRaises(ApprovalConflictError):
            create_request(self.service, request_id="req-1", idempotency_key="key-2")

    def test_create_rejects_non_pending_model(self) -> None:
        request = ApprovalRequest(
            request_id="approved-model",
            run_id="run-1",
            workflow_id="wf-1",
            node_id="node-1",
            title="Already approved",
            requester="alice",
            approver_users=("bob",),
            state=ApprovalState.APPROVED,
            created_at=T0,
            expires_at=T0 + timedelta(hours=1),
        )
        with self.assertRaises(ApprovalValidationError):
            self.service.create(request)

    def test_create_accepts_quorum_policy_string(self) -> None:
        request = create_request(
            self.service,
            approver_users=("bob", "carol", "dave"),
            policy="QUORUM(2)",
        )
        self.assertEqual(request.policy, ApprovalPolicy.of_quorum(2))

    def test_create_rejects_string_approver_iterables(self) -> None:
        with self.assertRaises(ApprovalValidationError):
            self.service.create(
                run_id="run-1",
                workflow_id="wf-1",
                node_id="node-1",
                title="Invalid approvers",
                requester="alice",
                approver_users="bob",  # type: ignore[arg-type]
                expires_at=T0 + timedelta(hours=1),
            )

    def test_create_redacts_secret_payload_values(self) -> None:
        request = create_request(
            self.service,
            payload_summary={"password": "hunter2", "environment": "prod"},
        )
        self.assertEqual(request.payload_summary["password"], REDACTED_VALUE)
        self.assertNotIn("hunter2", repr(request))

    def test_clock_injection_controls_expiry(self) -> None:
        create_request(self.service, request_id="req-1", expires_in=timedelta(hours=1))
        self.clock.advance(hours=1)
        expired = self.service.expire_due()
        self.assertEqual([request.request_id for request in expired], ["req-1"])


class DecisionAndAuthorizationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.service = ApprovalService(clock=self.clock)

    def test_direct_user_approves_any_one(self) -> None:
        create_request(self.service, request_id="req-1", approver_users=("bob",))
        updated = self.service.decide("req-1", "bob", Verdict.APPROVE)
        self.assertEqual(updated.state, ApprovalState.APPROVED)
        self.assertEqual(updated.version, 2)
        self.assertEqual(updated.decisions[0].approver, "bob")

    def test_unauthorized_user_is_denied(self) -> None:
        create_request(self.service, request_id="req-1", approver_users=("bob",))
        with self.assertRaises(ApprovalAuthorizationError):
            self.service.decide("req-1", "mallory", Verdict.APPROVE)

    def test_pair_membership_resolver_authorizes_group_member(self) -> None:
        service = ApprovalService(
            clock=self.clock,
            membership_resolver=lambda user, group: (user, group) == ("bob", "finance"),
        )
        create_request(service, request_id="req-1", approver_users=(), approver_groups=("finance",))
        updated = service.decide("req-1", "bob", Verdict.APPROVE)
        self.assertEqual(updated.state, ApprovalState.APPROVED)

    def test_single_arg_membership_resolver_returns_groups(self) -> None:
        def groups_for(user: str) -> set[str]:
            return {"finance"} if user == "bob" else set()

        service = ApprovalService(clock=self.clock, membership_resolver=groups_for)
        create_request(service, request_id="req-1", approver_users=(), approver_groups=("finance",))
        updated = service.decide("req-1", "bob", Verdict.APPROVE)
        self.assertEqual(updated.state, ApprovalState.APPROVED)

    def test_group_membership_defaults_to_deny_without_resolver(self) -> None:
        create_request(self.service, request_id="req-1", approver_users=(), approver_groups=("finance",))
        with self.assertRaises(ApprovalAuthorizationError):
            self.service.decide("req-1", "bob", Verdict.APPROVE)

    def test_membership_resolver_failure_fails_closed(self) -> None:
        def broken_resolver(user: str, group: str) -> bool:
            raise RuntimeError("directory unavailable")

        service = ApprovalService(clock=self.clock, membership_resolver=broken_resolver)
        create_request(service, request_id="req-1", approver_users=(), approver_groups=("finance",))
        with self.assertRaises(ApprovalAuthorizationError):
            service.decide("req-1", "bob", Verdict.APPROVE)

    def test_decide_missing_request_raises_not_found(self) -> None:
        with self.assertRaises(ApprovalNotFoundError):
            self.service.decide("missing", "bob", Verdict.APPROVE)

    def test_decide_expired_request_lazily_expires_it(self) -> None:
        events: list[ApprovalAuditEvent] = []
        self.service.add_audit_listener(events.append)
        create_request(self.service, request_id="req-1", approver_users=("bob",), expires_in=timedelta(hours=1))
        self.clock.advance(hours=1)
        with self.assertRaises(ApprovalStateError):
            self.service.decide("req-1", "bob", Verdict.APPROVE)
        self.assertEqual(self.service.get("req-1").state, ApprovalState.EXPIRED)
        self.assertEqual(events[-1].event_type, AuditEventType.EXPIRED)

    def test_decide_at_exact_expiry_expires(self) -> None:
        create_request(self.service, request_id="req-1", approver_users=("bob",), expires_in=timedelta(minutes=30))
        self.clock.advance(minutes=30)
        with self.assertRaises(ApprovalStateError):
            self.service.decide("req-1", "bob", Verdict.APPROVE)

    def test_decide_before_expiry_succeeds(self) -> None:
        create_request(self.service, request_id="req-1", approver_users=("bob",), expires_in=timedelta(minutes=30))
        self.clock.advance(minutes=29)
        updated = self.service.decide("req-1", "bob", Verdict.APPROVE)
        self.assertEqual(updated.state, ApprovalState.APPROVED)

    def test_decision_comment_length_is_enforced(self) -> None:
        create_request(self.service, request_id="req-1", approver_users=("bob",))
        with self.assertRaises(ApprovalValidationError):
            self.service.decide("req-1", "bob", Verdict.APPROVE, comment="x" * 1_001)

    def test_decision_channel_is_validated(self) -> None:
        create_request(self.service, request_id="req-1", approver_users=("bob",))
        with self.assertRaises(ApprovalValidationError):
            self.service.decide("req-1", "bob", Verdict.APPROVE, channel="")

    def test_decision_records_explicit_timestamp_and_channel(self) -> None:
        create_request(self.service, request_id="req-1", approver_users=("bob",))
        decided_at = T0 + timedelta(minutes=5)
        updated = self.service.decide(
            "req-1",
            "bob",
            Verdict.APPROVE,
            channel="email",
            decided_at=decided_at,
        )
        self.assertEqual(updated.decisions[0].decided_at, decided_at)
        self.assertEqual(updated.decisions[0].channel, "email")

    def test_expected_version_conflict_is_reported(self) -> None:
        create_request(self.service, request_id="req-1", approver_users=("bob",))
        with self.assertRaises(ApprovalVersionConflictError) as caught:
            self.service.decide("req-1", "bob", Verdict.APPROVE, expected_version=99)
        self.assertEqual(caught.exception.expected_version, 99)
        self.assertEqual(caught.exception.actual_version, 1)

    def test_expected_version_allows_successful_update(self) -> None:
        create_request(self.service, request_id="req-1", approver_users=("bob", "carol"), policy=ApprovalPolicy.all())
        updated = self.service.decide("req-1", "bob", Verdict.APPROVE, expected_version=1)
        self.assertEqual(updated.version, 2)

    def test_all_policy_requires_every_approver(self) -> None:
        create_request(self.service, request_id="req-1", approver_users=("bob", "carol"), policy=ApprovalPolicy.all())
        pending = self.service.decide("req-1", "bob", Verdict.APPROVE)
        self.assertEqual(pending.state, ApprovalState.PENDING)
        approved = self.service.decide("req-1", "carol", Verdict.APPROVE)
        self.assertEqual(approved.state, ApprovalState.APPROVED)

    def test_all_policy_rejection_short_circuits(self) -> None:
        create_request(self.service, request_id="req-1", approver_users=("bob", "carol"), policy=ApprovalPolicy.all())
        rejected = self.service.decide("req-1", "bob", Verdict.REJECT)
        self.assertEqual(rejected.state, ApprovalState.REJECTED)
        self.assertEqual(rejected.version, 2)

    def test_majority_policy_handles_abstention(self) -> None:
        create_request(
            self.service,
            request_id="req-1",
            approver_users=("bob", "carol", "dave"),
            policy=ApprovalPolicy.majority(),
        )
        self.service.decide("req-1", "bob", Verdict.APPROVE)
        pending = self.service.decide("req-1", "carol", Verdict.ABSTAIN)
        self.assertEqual(pending.state, ApprovalState.PENDING)
        approved = self.service.decide("req-1", "dave", Verdict.APPROVE)
        self.assertEqual(approved.state, ApprovalState.APPROVED)

    def test_quorum_policy_approves_at_threshold(self) -> None:
        create_request(
            self.service,
            request_id="req-1",
            approver_users=("bob", "carol", "dave", "erin"),
            policy=ApprovalPolicy.of_quorum(3),
        )
        self.service.decide("req-1", "bob", Verdict.APPROVE)
        self.service.decide("req-1", "carol", Verdict.APPROVE)
        approved = self.service.decide("req-1", "dave", Verdict.APPROVE)
        self.assertEqual(approved.state, ApprovalState.APPROVED)

    def test_duplicate_same_verdict_after_approval_is_idempotent(self) -> None:
        create_request(self.service, request_id="req-1", approver_users=("bob",))
        first = self.service.decide("req-1", "bob", Verdict.APPROVE)
        replay = self.service.decide("req-1", "bob", Verdict.APPROVE)
        self.assertEqual(replay, first)
        self.assertEqual(replay.version, 2)
        self.assertEqual(len(replay.decisions), 1)

    def test_duplicate_same_verdict_while_pending_is_idempotent(self) -> None:
        create_request(self.service, request_id="req-1", approver_users=("bob", "carol"), policy=ApprovalPolicy.all())
        first = self.service.decide("req-1", "bob", Verdict.APPROVE)
        replay = self.service.decide("req-1", "bob", Verdict.APPROVE)
        self.assertEqual(replay, first)
        self.assertEqual(len(replay.decisions), 1)

    def test_change_of_mind_is_denied_by_default(self) -> None:
        create_request(self.service, request_id="req-1", approver_users=("bob", "carol"), policy=ApprovalPolicy.all())
        self.service.decide("req-1", "bob", Verdict.APPROVE)
        with self.assertRaises(DuplicateDecisionError):
            self.service.decide("req-1", "bob", Verdict.REJECT)

    def test_change_of_mind_allowed_appends_history_and_recomputes(self) -> None:
        service = ApprovalService(clock=self.clock, allow_change_of_mind=True)
        create_request(service, request_id="req-1", approver_users=("bob", "carol"), policy=ApprovalPolicy.all())
        service.decide("req-1", "bob", Verdict.APPROVE)
        rejected = service.decide("req-1", "bob", Verdict.REJECT)
        self.assertEqual(rejected.state, ApprovalState.REJECTED)
        self.assertEqual(len(rejected.decisions), 2)
        self.assertEqual(rejected.decisions[-1].verdict, Verdict.REJECT)
        self.assertEqual(rejected.version, 3)

    def test_change_of_mind_allowed_can_reach_majority(self) -> None:
        service = ApprovalService(clock=self.clock, allow_change_of_mind=True)
        create_request(
            service,
            request_id="req-1",
            approver_users=("bob", "carol", "dave"),
            policy=ApprovalPolicy.majority(),
        )
        service.decide("req-1", "bob", Verdict.REJECT)
        service.decide("req-1", "carol", Verdict.APPROVE)
        approved = service.decide("req-1", "bob", Verdict.APPROVE)
        self.assertEqual(approved.state, ApprovalState.APPROVED)

    def test_new_decision_after_terminal_state_is_rejected(self) -> None:
        create_request(self.service, request_id="req-1", approver_users=("bob", "carol"))
        self.service.decide("req-1", "bob", Verdict.APPROVE)
        with self.assertRaises(ApprovalStateError):
            self.service.decide("req-1", "carol", Verdict.REJECT)

    def test_same_verdict_after_cancellation_is_rejected(self) -> None:
        create_request(self.service, request_id="req-1", approver_users=("bob",))
        self.service.cancel("req-1", "alice")
        with self.assertRaises(ApprovalStateError):
            self.service.decide("req-1", "bob", Verdict.APPROVE)

    def test_same_verdict_after_expiry_sweep_is_rejected(self) -> None:
        create_request(
            self.service,
            request_id="req-1",
            approver_users=("bob", "carol"),
            policy=ApprovalPolicy.all(),
            expires_in=timedelta(hours=1),
        )
        self.service.decide("req-1", "bob", Verdict.APPROVE)
        self.clock.advance(hours=1)
        self.service.expire_due()
        with self.assertRaises(ApprovalStateError):
            self.service.decide("req-1", "bob", Verdict.APPROVE)


class CancelAndListTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.service = ApprovalService(
            clock=self.clock,
            admin_users={"admin-1"},
            admin_resolver=lambda actor: actor == "ops-admin",
        )

    def test_requester_can_cancel_pending_request(self) -> None:
        create_request(self.service, request_id="req-1", requester="alice")
        cancelled = self.service.cancel("req-1", "alice")
        self.assertEqual(cancelled.state, ApprovalState.CANCELLED)
        self.assertEqual(cancelled.version, 2)

    def test_configured_admin_user_can_cancel(self) -> None:
        create_request(self.service, request_id="req-1")
        cancelled = self.service.cancel("req-1", "admin-1")
        self.assertEqual(cancelled.state, ApprovalState.CANCELLED)

    def test_admin_resolver_can_cancel(self) -> None:
        create_request(self.service, request_id="req-1")
        cancelled = self.service.cancel("req-1", "ops-admin")
        self.assertEqual(cancelled.state, ApprovalState.CANCELLED)

    def test_unrelated_user_cannot_cancel(self) -> None:
        create_request(self.service, request_id="req-1")
        with self.assertRaises(ApprovalAuthorizationError):
            self.service.cancel("req-1", "mallory")

    def test_cancel_after_terminal_state_is_rejected(self) -> None:
        create_request(self.service, request_id="req-1", approver_users=("bob",))
        self.service.decide("req-1", "bob", Verdict.APPROVE)
        with self.assertRaises(ApprovalStateError):
            self.service.cancel("req-1", "alice")

    def test_cancel_is_idempotent_for_authorized_actor(self) -> None:
        create_request(self.service, request_id="req-1")
        first = self.service.cancel("req-1", "alice")
        replay = self.service.cancel("req-1", "alice")
        self.assertEqual(replay, first)
        self.assertEqual(replay.version, 2)

    def test_list_filters_by_state(self) -> None:
        create_request(self.service, request_id="req-1", approver_users=("bob",))
        create_request(self.service, request_id="req-2", approver_users=("bob",))
        self.service.decide("req-2", "bob", Verdict.APPROVE)
        pending = self.service.list(state=ApprovalState.PENDING)
        approved = self.service.list(state="approved")
        self.assertEqual([request.request_id for request in pending], ["req-1"])
        self.assertEqual([request.request_id for request in approved], ["req-2"])

    def test_list_filters_by_tenant_and_run(self) -> None:
        create_request(self.service, request_id="req-1", tenant_id="tenant-a", run_id="run-a")
        create_request(self.service, request_id="req-2", tenant_id="tenant-b", run_id="run-b")
        create_request(self.service, request_id="req-3", tenant_id="tenant-a", run_id="run-b")
        self.assertEqual(
            [request.request_id for request in self.service.list(tenant_id="tenant-a")],
            ["req-1", "req-3"],
        )
        self.assertEqual(
            [request.request_id for request in self.service.list(run_id="run-b")],
            ["req-2", "req-3"],
        )
        self.assertEqual(
            [
                request.request_id
                for request in self.service.list(tenant_id="tenant-a", run_id="run-b")
            ],
            ["req-3"],
        )

    def test_list_approver_defaults_to_pending_inbox(self) -> None:
        create_request(self.service, request_id="req-1", approver_users=("bob",))
        create_request(self.service, request_id="req-2", approver_users=("bob",))
        self.service.decide("req-2", "bob", Verdict.APPROVE)
        self.assertEqual(
            [request.request_id for request in self.service.list(approver="bob")],
            ["req-1"],
        )
        self.assertEqual(
            [
                request.request_id
                for request in self.service.list(approver="bob", state=ApprovalState.APPROVED)
            ],
            ["req-2"],
        )

    def test_list_pending_for_alias_matches_approver_filter(self) -> None:
        create_request(self.service, request_id="req-1", approver_users=("bob",))
        create_request(self.service, request_id="req-2", approver_users=("carol",))
        self.assertEqual(
            [request.request_id for request in self.service.list(pending_for="bob")],
            ["req-1"],
        )

    def test_list_filters_by_group(self) -> None:
        create_request(self.service, request_id="req-1", approver_users=(), approver_groups=("finance",))
        create_request(self.service, request_id="req-2", approver_users=("bob",))
        self.assertEqual(
            [request.request_id for request in self.service.list(group="finance")],
            ["req-1"],
        )

    def test_list_offset_and_limit_paginate(self) -> None:
        for index in range(1, 6):
            create_request(self.service, request_id=f"req-{index}")
        page = self.service.list(offset=1, limit=2)
        self.assertEqual([request.request_id for request in page], ["req-2", "req-3"])

    def test_list_page_returns_total_and_next_offset(self) -> None:
        for index in range(1, 6):
            create_request(self.service, request_id=f"req-{index}")
        page = self.service.list_page(offset=0, limit=2)
        self.assertEqual(page.total, 5)
        self.assertEqual([request.request_id for request in page.items], ["req-1", "req-2"])
        self.assertTrue(page.has_more)
        self.assertEqual(page.next_offset, 2)

    def test_list_page_number_style(self) -> None:
        for index in range(1, 6):
            create_request(self.service, request_id=f"req-{index}")
        page = self.service.list_page(page=2, page_size=2)
        self.assertEqual(page.offset, 2)
        self.assertEqual(page.limit, 2)
        self.assertEqual([request.request_id for request in page.items], ["req-3", "req-4"])

    def test_list_rejects_invalid_pagination(self) -> None:
        for kwargs in (
            {"offset": -1},
            {"limit": 0},
            {"limit": 1_001},
            {"page": 0},
            {"page": 1, "page_size": 0},
            {"offset": 1, "page": 1},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ApprovalValidationError):
                    self.service.list(**kwargs)

    def test_list_rejects_invalid_state_filter(self) -> None:
        with self.assertRaises(ApprovalValidationError):
            self.service.list(state="unknown")

    def test_list_sorts_by_creation_time_then_id(self) -> None:
        create_request(self.service, request_id="req-z")
        self.clock.advance(minutes=1)
        create_request(self.service, request_id="req-a")
        self.assertEqual(
            [request.request_id for request in self.service.list()],
            ["req-z", "req-a"],
        )

    def test_pending_for_user_includes_group_members(self) -> None:
        service = ApprovalService(
            clock=self.clock,
            membership_resolver=lambda user, group: user == "bob" and group == "finance",
        )
        create_request(service, request_id="req-1", approver_users=(), approver_groups=("finance",))
        self.assertEqual(
            [request.request_id for request in service.pending_for_user("bob")],
            ["req-1"],
        )

    def test_pending_for_user_excludes_terminal_requests(self) -> None:
        create_request(self.service, request_id="req-1", approver_users=("bob",))
        create_request(self.service, request_id="req-2", approver_users=("bob",))
        self.service.decide("req-2", "bob", Verdict.APPROVE)
        self.assertEqual(
            [request.request_id for request in self.service.pending_for_user("bob")],
            ["req-1"],
        )

    def test_pending_for_group_inbox(self) -> None:
        create_request(self.service, request_id="req-1", approver_users=(), approver_groups=("finance",))
        create_request(self.service, request_id="req-2", approver_users=("bob",))
        self.assertEqual(
            [request.request_id for request in self.service.pending_for_group("finance")],
            ["req-1"],
        )


class ExpiryStatsAuditAndConcurrencyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.service = ApprovalService(clock=self.clock)

    def test_expire_due_sweeps_only_due_open_requests(self) -> None:
        create_request(self.service, request_id="req-1", expires_in=timedelta(hours=1))
        create_request(self.service, request_id="req-2", expires_in=timedelta(hours=2))
        self.clock.advance(hours=1)
        expired = self.service.expire_due()
        self.assertEqual([request.request_id for request in expired], ["req-1"])
        self.assertEqual(self.service.get("req-1").state, ApprovalState.EXPIRED)
        self.assertEqual(self.service.get("req-2").state, ApprovalState.PENDING)

    def test_expire_due_skips_terminal_requests(self) -> None:
        create_request(self.service, request_id="req-1", approver_users=("bob",), expires_in=timedelta(hours=1))
        self.service.decide("req-1", "bob", Verdict.APPROVE)
        self.clock.advance(hours=2)
        self.assertEqual(self.service.expire_due(), ())
        self.assertEqual(self.service.get("req-1").state, ApprovalState.APPROVED)

    def test_expire_due_is_idempotent(self) -> None:
        create_request(self.service, request_id="req-1", expires_in=timedelta(hours=1))
        self.clock.advance(hours=1)
        first = self.service.expire_due()
        second = self.service.expire_due()
        self.assertEqual(len(first), 1)
        self.assertEqual(second, ())
        self.assertEqual(self.service.get("req-1").version, 2)

    def test_expire_due_emits_expired_audit_event(self) -> None:
        events: list[ApprovalAuditEvent] = []
        self.service.add_audit_listener(events.append)
        create_request(self.service, request_id="req-1", expires_in=timedelta(hours=1))
        self.clock.advance(hours=1)
        self.service.expire_due()
        self.assertEqual(events[-1].event_type, AuditEventType.EXPIRED)

    def test_stats_counts_each_state(self) -> None:
        create_request(self.service, request_id="req-1", expires_in=timedelta(minutes=30))
        create_request(self.service, request_id="req-2", approver_users=("bob",))
        create_request(self.service, request_id="req-3", approver_users=("bob", "carol"), policy=ApprovalPolicy.all())
        create_request(self.service, request_id="req-4", approver_users=("bob",))
        self.service.decide("req-2", "bob", Verdict.APPROVE)
        self.service.decide("req-3", "bob", Verdict.REJECT)
        self.clock.advance(minutes=30)
        self.service.expire_due()
        stats = self.service.stats()
        self.assertEqual(stats.total, 4)
        self.assertEqual(stats.counts_by_state[ApprovalState.PENDING], 1)
        self.assertEqual(stats.counts_by_state[ApprovalState.APPROVED], 1)
        self.assertEqual(stats.counts_by_state[ApprovalState.REJECTED], 1)
        self.assertEqual(stats.counts_by_state[ApprovalState.EXPIRED], 1)

    def test_stats_median_latency_for_even_sample(self) -> None:
        create_request(self.service, request_id="req-1", approver_users=("bob",), expires_in=timedelta(hours=3))
        self.clock.advance(minutes=10)
        self.service.decide("req-1", "bob", Verdict.APPROVE)
        create_request(self.service, request_id="req-2", approver_users=("bob",), expires_in=timedelta(hours=3))
        self.clock.advance(minutes=20)
        self.service.decide("req-2", "bob", Verdict.APPROVE)
        self.assertEqual(self.service.stats().median_decision_latency_seconds, 900.0)

    def test_stats_median_latency_for_odd_sample(self) -> None:
        for request_id, advance_minutes in (("req-1", 5), ("req-2", 15), ("req-3", 45)):
            create_request(
                self.service,
                request_id=request_id,
                approver_users=("bob",),
                expires_in=timedelta(hours=3),
            )
            self.clock.advance(minutes=advance_minutes)
            self.service.decide(request_id, "bob", Verdict.APPROVE)
        self.assertEqual(self.service.stats().median_decision_latency_seconds, 900.0)

    def test_stats_filters_by_tenant(self) -> None:
        create_request(self.service, request_id="req-1", tenant_id="tenant-a", approver_users=("bob",))
        create_request(self.service, request_id="req-2", tenant_id="tenant-b", approver_users=("bob",))
        self.service.decide("req-1", "bob", Verdict.APPROVE)
        self.service.decide("req-2", "bob", Verdict.APPROVE)
        stats = self.service.stats(tenant_id="tenant-a")
        self.assertEqual(stats.total, 1)
        self.assertEqual(stats.counts_by_state[ApprovalState.APPROVED], 1)

    def test_stats_without_decisions_has_no_latency(self) -> None:
        create_request(self.service, request_id="req-1")
        stats = self.service.stats()
        self.assertIsNone(stats.median_decision_latency_seconds)

    def test_audit_sequence_created_decision_decided(self) -> None:
        events: list[ApprovalAuditEvent] = []
        self.service.add_audit_listener(events.append)
        create_request(self.service, request_id="req-1", approver_users=("bob",))
        self.service.decide("req-1", "bob", Verdict.APPROVE)
        self.assertEqual(
            [event.event_type for event in events],
            [AuditEventType.CREATED, AuditEventType.DECISION, AuditEventType.DECIDED],
        )

    def test_audit_listener_exception_is_isolated(self) -> None:
        received: list[ApprovalAuditEvent] = []

        def broken_listener(event: ApprovalAuditEvent) -> None:
            raise RuntimeError("listener failed")

        service = ApprovalService(clock=self.clock, audit_hooks=(broken_listener, received.append))
        request = create_request(service, request_id="req-1")
        self.assertEqual(request.request_id, "req-1")
        self.assertEqual(len(received), 1)

    def test_add_and_remove_audit_listener(self) -> None:
        received: list[ApprovalAuditEvent] = []
        self.service.add_audit_listener(received.append)
        create_request(self.service, request_id="req-1")
        self.assertTrue(self.service.remove_audit_listener(received.append))
        create_request(self.service, request_id="req-2")
        self.assertEqual(len(received), 1)
        self.assertFalse(self.service.remove_audit_listener(received.append))

    def test_audit_events_do_not_include_payload_or_comments(self) -> None:
        events: list[ApprovalAuditEvent] = []
        self.service.add_audit_listener(events.append)
        create_request(
            self.service,
            request_id="req-1",
            approver_users=("bob",),
            payload_summary={"password": "hunter2"},
        )
        self.service.decide("req-1", "bob", Verdict.APPROVE, comment="private-comment")
        serialized = str([event.to_dict() for event in events])
        self.assertNotIn("hunter2", serialized)
        self.assertNotIn("private-comment", serialized)
        self.assertNotIn("password", serialized)

    def test_concurrent_same_verdict_is_idempotent(self) -> None:
        events: list[ApprovalAuditEvent] = []
        self.service.add_audit_listener(events.append)
        create_request(self.service, request_id="req-1", approver_users=("bob",))

        def approve(_: int) -> ApprovalRequest:
            return self.service.decide("req-1", "bob", Verdict.APPROVE)

        with ThreadPoolExecutor(max_workers=8) as executor:
            results = list(executor.map(approve, range(8)))
        self.assertEqual(len({request.version for request in results}), 1)
        self.assertEqual(len(self.service.get("req-1").decisions), 1)
        self.assertEqual(
            [event.event_type for event in events],
            [AuditEventType.CREATED, AuditEventType.DECISION, AuditEventType.DECIDED],
        )

    def test_concurrent_idempotent_create_returns_one_request(self) -> None:
        def create(_: int) -> ApprovalRequest:
            return create_request(self.service, idempotency_key="shared-key")

        with ThreadPoolExecutor(max_workers=8) as executor:
            results = list(executor.map(create, range(8)))
        self.assertEqual(len({request.request_id for request in results}), 1)
        self.assertEqual(len(self.service), 1)

    def test_snapshot_is_sorted_by_created_at(self) -> None:
        create_request(self.service, request_id="req-z")
        self.clock.advance(minutes=1)
        create_request(self.service, request_id="req-a")
        self.assertEqual(
            [request.request_id for request in self.service.snapshot()],
            ["req-z", "req-a"],
        )

    def test_get_missing_request_raises(self) -> None:
        with self.assertRaises(ApprovalNotFoundError):
            self.service.get("missing")

    def test_service_constructor_type_checks(self) -> None:
        with self.assertRaises(TypeError):
            ApprovalService(clock=object())  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            ApprovalService(membership_resolver="not-callable")  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            ApprovalService(allow_change_of_mind=1)  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
