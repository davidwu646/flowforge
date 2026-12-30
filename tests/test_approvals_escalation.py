"""Unit tests for approval escalation, delegation, and out-of-office routing."""

from __future__ import annotations

import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from flowforge.approvals import (
    ApprovalAuditEvent,
    ApprovalAuthorizationError,
    ApprovalPolicy,
    ApprovalRequest,
    ApprovalService,
    ApprovalState,
    ApprovalVersionConflictError,
    AuditEventType,
    Delegate,
    DelegationResolver,
    EscalationAction,
    EscalationActionType,
    EscalationEngine,
    EscalationPolicy,
    EscalationValidationError,
    ExpiryAction,
    OutOfOffice,
    OutOfOfficeWindow,
    Verdict,
)

UTC = timezone.utc
T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


class FakeClock:
    """Deterministic UTC clock for approval escalation tests."""

    def __init__(self, value: datetime = T0) -> None:
        self.value = value

    def __call__(self) -> datetime:
        return self.value

    def now(self) -> datetime:
        return self.value

    def advance(self, **kwargs: float) -> datetime:
        self.value += timedelta(**kwargs)
        return self.value


def open_request(
    service: ApprovalService,
    *,
    request_id: str = "req-1",
    approver_users: tuple[str, ...] = ("bob",),
    approver_groups: tuple[str, ...] = (),
    tenant_id: str = "tenant-1",
    workflow_id: str = "wf-1",
    expires_in: timedelta = timedelta(hours=10),
    policy: ApprovalPolicy | None = None,
) -> ApprovalRequest:
    return service.create(
        request_id=request_id,
        run_id=f"run-{request_id}",
        workflow_id=workflow_id,
        node_id="approval-node",
        tenant_id=tenant_id,
        title=f"Approval {request_id}",
        requester="requester",
        approver_users=approver_users,
        approver_groups=approver_groups,
        policy=ApprovalPolicy.any_one() if policy is None else policy,
        expires_at=service.current_time() + expires_in,
    )


class EscalationPolicyTests(unittest.TestCase):
    def test_default_policy_values(self) -> None:
        policy = EscalationPolicy()
        self.assertEqual(policy.remind_after, timedelta(hours=1))
        self.assertEqual(policy.escalate_after, timedelta(hours=4))
        self.assertEqual(policy.expiry_action, ExpiryAction.AUTO_REJECT)
        self.assertEqual(policy.max_escalations, 1)
        self.assertEqual(policy.max_reminders, 10)
        self.assertEqual(policy.max_reminder_interval, timedelta(hours=24))

    def test_duration_values_accept_seconds(self) -> None:
        policy = EscalationPolicy(remind_after=30, escalate_after=120)
        self.assertEqual(policy.remind_after, timedelta(seconds=30))
        self.assertEqual(policy.escalate_after, timedelta(minutes=2))

    def test_nonpositive_durations_are_rejected(self) -> None:
        for kwargs in (
            {"remind_after": timedelta(0)},
            {"remind_after": -1},
            {"escalate_after": timedelta(0)},
            {"escalate_after": -5},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(EscalationValidationError):
                    EscalationPolicy(**kwargs)  # type: ignore[arg-type]

    def test_backoff_multiplier_is_validated(self) -> None:
        for value in (0.5, float("inf"), True, "2"):
            with self.subTest(value=value):
                with self.assertRaises(EscalationValidationError):
                    EscalationPolicy(backoff_multiplier=value)  # type: ignore[arg-type]

    def test_counts_and_groups_are_validated(self) -> None:
        with self.assertRaises(EscalationValidationError):
            EscalationPolicy(max_escalations=-1)
        with self.assertRaises(EscalationValidationError):
            EscalationPolicy(max_escalations=1_001)
        with self.assertRaises(EscalationValidationError):
            EscalationPolicy(max_reminders=-1)
        with self.assertRaises(EscalationValidationError):
            EscalationPolicy(max_reminders=10_001)
        policy = EscalationPolicy(escalate_to_groups=("managers", "managers", "execs"))
        self.assertEqual(policy.escalate_to_groups, ("managers", "execs"))

    def test_expiry_action_is_coerced_and_mapped(self) -> None:
        self.assertEqual(EscalationPolicy(expiry_action="auto-reject").expiry_action, ExpiryAction.AUTO_REJECT)
        self.assertEqual(
            EscalationPolicy(expiry_action=ExpiryAction.AUTO_APPROVE).expiry_target_state,
            ApprovalState.APPROVED,
        )
        self.assertEqual(
            EscalationPolicy(expiry_action="AUTO_REJECT").expiry_target_state,
            ApprovalState.REJECTED,
        )
        self.assertIsNone(EscalationPolicy(expiry_action="leave").expiry_target_state)

    def test_reminder_schedule_doubles(self) -> None:
        policy = EscalationPolicy(
            remind_after=timedelta(hours=1),
            backoff_multiplier=2.0,
            max_reminder_interval=timedelta(hours=24),
        )
        self.assertEqual(policy.reminder_due_at(T0, 0), T0 + timedelta(hours=1))
        self.assertEqual(policy.reminder_due_at(T0, 1), T0 + timedelta(hours=3))
        self.assertEqual(policy.reminder_due_at(T0, 2), T0 + timedelta(hours=7))
        self.assertEqual(policy.reminder_due_at(T0, 3), T0 + timedelta(hours=15))

    def test_reminder_schedule_caps_interval(self) -> None:
        policy = EscalationPolicy(
            remind_after=timedelta(hours=1),
            backoff_multiplier=2.0,
            max_reminder_interval=timedelta(hours=4),
        )
        expected_hours = (1, 3, 7, 11, 15)
        for index, hours in enumerate(expected_hours):
            with self.subTest(index=index):
                self.assertEqual(policy.reminder_due_at(T0, index), T0 + timedelta(hours=hours))

    def test_reminder_schedule_rejects_invalid_index_and_interval(self) -> None:
        with self.assertRaises(EscalationValidationError):
            EscalationPolicy().reminder_due_at(T0, -1)
        with self.assertRaises(EscalationValidationError):
            EscalationPolicy().reminder_due_at(T0, True)  # type: ignore[arg-type]
        with self.assertRaises(EscalationValidationError):
            EscalationPolicy(
                remind_after=timedelta(hours=2),
                max_reminder_interval=timedelta(hours=1),
            )

    def test_default_max_interval_tracks_long_reminder_delay(self) -> None:
        policy = EscalationPolicy(remind_after=timedelta(hours=48))
        self.assertEqual(policy.max_reminder_interval, timedelta(hours=48))


class EscalationActionAndEngineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.service = ApprovalService(clock=self.clock)

    def test_action_aliases_serialization_and_target_coercion(self) -> None:
        action = EscalationAction(
            action_type=EscalationActionType.EXPIRE,
            request_id="req-1",
            due_at=T0,
            version=2,
            target_state="REJECTED",  # type: ignore[arg-type]
        )
        self.assertEqual(action.kind, EscalationActionType.EXPIRE)
        self.assertEqual(action.action, EscalationActionType.EXPIRE)
        self.assertEqual(action.scheduled_for, T0)
        self.assertEqual(action.target_state, ApprovalState.REJECTED)
        self.assertEqual(action.to_dict()["action_type"], "expire")

    def test_action_validation(self) -> None:
        with self.assertRaises(EscalationValidationError):
            EscalationAction(EscalationActionType.REMIND, "req-1", T0, version=0)
        with self.assertRaises(EscalationValidationError):
            EscalationAction(EscalationActionType.REMIND, "req-1", T0, reminder_number=0)
        with self.assertRaises(EscalationValidationError):
            EscalationAction(EscalationActionType.ESCALATE, "req-1", T0, groups="managers")  # type: ignore[arg-type]

    def test_scan_before_threshold_is_empty(self) -> None:
        open_request(self.service)
        engine = EscalationEngine(self.service, EscalationPolicy(), clock=self.clock)
        self.assertEqual(engine.scan(T0 + timedelta(minutes=59)), ())

    def test_scan_due_reminder_is_pure(self) -> None:
        request = open_request(self.service)
        engine = EscalationEngine(self.service, EscalationPolicy(), clock=self.clock)
        due = T0 + timedelta(hours=1)
        actions = engine.scan(due)
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0].action_type, EscalationActionType.REMIND)
        self.assertEqual(actions[0].reminder_number, 1)
        self.assertEqual(actions[0].due_at, due)
        self.assertEqual(self.service.get(request.request_id).version, 1)
        self.assertEqual(self.service.get(request.request_id).reminder_history, ())

    def test_apply_reminder_records_history_and_version(self) -> None:
        request = open_request(self.service)
        engine = EscalationEngine(self.service, EscalationPolicy(), clock=self.clock)
        due = T0 + timedelta(hours=1)
        actions = engine.scan(due)
        notified: list[EscalationAction] = []
        applied = engine.apply(actions, notified.append, now=due)
        updated = self.service.get(request.request_id)
        self.assertEqual(applied, actions)
        self.assertEqual(notified, list(actions))
        self.assertEqual(updated.version, 2)
        self.assertEqual(len(updated.reminder_history), 1)
        record = updated.reminder_history[0]
        self.assertEqual(record.reminded_at, due)
        self.assertEqual(record.scheduled_for, due)
        self.assertEqual(record.reminder_number, 1)

    def test_second_reminder_uses_backoff(self) -> None:
        open_request(self.service)
        engine = EscalationEngine(self.service, EscalationPolicy(), clock=self.clock)
        engine.apply(engine.scan(T0 + timedelta(hours=1)), lambda action: None, now=T0 + timedelta(hours=1))
        self.assertEqual(engine.scan(T0 + timedelta(hours=2, minutes=59)), ())
        second = engine.scan(T0 + timedelta(hours=3))
        self.assertEqual(len(second), 1)
        self.assertEqual(second[0].reminder_number, 2)

    def test_later_reminders_follow_capped_schedule(self) -> None:
        policy = EscalationPolicy(
            remind_after=timedelta(hours=1),
            max_reminder_interval=timedelta(hours=4),
            max_reminders=5,
            expiry_action=ExpiryAction.LEAVE,
        )
        open_request(self.service, expires_in=timedelta(hours=100))
        engine = EscalationEngine(self.service, policy, clock=self.clock)
        for index, hours in enumerate((1, 3, 7, 11, 15)):
            moment = T0 + timedelta(hours=hours)
            actions = engine.scan(moment)
            self.assertEqual(len(actions), 1)
            self.assertEqual(actions[0].reminder_number, index + 1)
            engine.apply(actions, lambda action: None, now=moment)
        self.assertEqual(engine.scan(T0 + timedelta(hours=50)), ())

    def test_max_reminders_stops_further_reminders(self) -> None:
        policy = EscalationPolicy(
            max_reminders=2,
            expiry_action=ExpiryAction.LEAVE,
        )
        open_request(self.service, expires_in=timedelta(hours=100))
        engine = EscalationEngine(self.service, policy, clock=self.clock)
        for hours in (1, 3):
            moment = T0 + timedelta(hours=hours)
            engine.apply(engine.scan(moment), lambda action: None, now=moment)
        self.assertEqual(engine.scan(T0 + timedelta(hours=20)), ())

    def test_escalation_takes_priority_over_reminder(self) -> None:
        policy = EscalationPolicy(
            remind_after=timedelta(hours=1),
            escalate_after=timedelta(hours=4),
            escalate_to_groups=("managers",),
        )
        open_request(self.service)
        engine = EscalationEngine(self.service, policy, clock=self.clock)
        actions = engine.scan(T0 + timedelta(hours=4))
        self.assertEqual([action.action_type for action in actions], [EscalationActionType.ESCALATE])
        self.assertEqual(actions[0].groups, ("managers",))
        self.assertEqual(actions[0].escalation_number, 1)

    def test_apply_escalation_records_groups_state_and_history(self) -> None:
        policy = EscalationPolicy(
            escalate_after=timedelta(hours=2),
            escalate_to_groups=("managers", "executives"),
        )
        request = open_request(self.service)
        engine = EscalationEngine(self.service, policy, clock=self.clock)
        moment = T0 + timedelta(hours=2)
        engine.apply(engine.scan(moment), lambda action: None, now=moment)
        updated = self.service.get(request.request_id)
        self.assertEqual(updated.state, ApprovalState.ESCALATED)
        self.assertEqual(updated.version, 2)
        self.assertEqual(updated.escalated_to_groups, ("managers", "executives"))
        self.assertEqual(len(updated.escalation_history), 1)
        self.assertEqual(updated.escalation_history[0].escalation_number, 1)

    def test_escalated_group_member_can_decide(self) -> None:
        service = ApprovalService(
            clock=self.clock,
            membership_resolver=lambda user, group: (user, group) == ("dave", "managers"),
        )
        open_request(service)
        policy = EscalationPolicy(
            escalate_after=timedelta(hours=2),
            escalate_to_groups=("managers",),
        )
        engine = EscalationEngine(service, policy, clock=self.clock)
        moment = T0 + timedelta(hours=2)
        engine.apply(engine.scan(moment), lambda action: None, now=moment)
        approved = service.decide("req-1", "dave", Verdict.APPROVE)
        self.assertEqual(approved.state, ApprovalState.APPROVED)

    def test_original_approver_can_still_decide_after_escalation(self) -> None:
        open_request(self.service)
        policy = EscalationPolicy(
            escalate_after=timedelta(hours=2),
            escalate_to_groups=("managers",),
        )
        engine = EscalationEngine(self.service, policy, clock=self.clock)
        moment = T0 + timedelta(hours=2)
        engine.apply(engine.scan(moment), lambda action: None, now=moment)
        approved = self.service.decide("req-1", "bob", Verdict.APPROVE)
        self.assertEqual(approved.state, ApprovalState.APPROVED)

    def test_max_escalations_stops_further_escalation(self) -> None:
        policy = EscalationPolicy(
            escalate_after=timedelta(hours=2),
            escalate_to_groups=("managers",),
            max_escalations=1,
            max_reminders=0,
            expiry_action=ExpiryAction.LEAVE,
        )
        open_request(self.service, expires_in=timedelta(hours=100))
        engine = EscalationEngine(self.service, policy, clock=self.clock)
        moment = T0 + timedelta(hours=2)
        engine.apply(engine.scan(moment), lambda action: None, now=moment)
        later = engine.scan(T0 + timedelta(hours=20))
        self.assertFalse(any(action.action_type is EscalationActionType.ESCALATE for action in later))

    def test_second_escalation_is_anchored_to_first(self) -> None:
        policy = EscalationPolicy(
            escalate_after=timedelta(hours=4),
            escalate_to_groups=("managers",),
            max_escalations=2,
            max_reminders=0,
            expiry_action=ExpiryAction.LEAVE,
        )
        open_request(self.service, expires_in=timedelta(hours=20))
        engine = EscalationEngine(self.service, policy, clock=self.clock)
        first_time = T0 + timedelta(hours=4)
        engine.apply(engine.scan(first_time), lambda action: None, now=first_time)
        self.assertEqual(engine.scan(T0 + timedelta(hours=7)), ())
        second_actions = engine.scan(T0 + timedelta(hours=8))
        self.assertEqual(len(second_actions), 1)
        self.assertEqual(second_actions[0].action_type, EscalationActionType.ESCALATE)
        self.assertEqual(second_actions[0].escalation_number, 2)
        engine.apply(second_actions, lambda action: None, now=T0 + timedelta(hours=8))
        self.assertEqual(len(self.service.get("req-1").escalation_history), 2)

    def test_reminder_after_escalation_uses_escalation_anchor(self) -> None:
        policy = EscalationPolicy(
            remind_after=timedelta(hours=1),
            escalate_after=timedelta(hours=4),
            escalate_to_groups=("managers",),
            max_escalations=1,
            expiry_action=ExpiryAction.LEAVE,
        )
        open_request(self.service, expires_in=timedelta(hours=20))
        engine = EscalationEngine(self.service, policy, clock=self.clock)
        escalation_time = T0 + timedelta(hours=4)
        engine.apply(engine.scan(escalation_time), lambda action: None, now=escalation_time)
        self.assertEqual(engine.scan(T0 + timedelta(hours=4, minutes=30)), ())
        reminders = engine.scan(T0 + timedelta(hours=5))
        self.assertEqual(len(reminders), 1)
        self.assertEqual(reminders[0].action_type, EscalationActionType.REMIND)

    def test_expiry_actions_are_produced_by_policy(self) -> None:
        cases = (
            (ExpiryAction.AUTO_REJECT, ApprovalState.REJECTED),
            (ExpiryAction.AUTO_APPROVE, ApprovalState.APPROVED),
        )
        for expiry_action, target in cases:
            with self.subTest(expiry_action=expiry_action):
                service = ApprovalService(clock=self.clock)
                open_request(service, expires_in=timedelta(hours=2))
                policy = EscalationPolicy(
                    expiry_action=expiry_action,
                    max_reminders=0,
                    max_escalations=0,
                )
                engine = EscalationEngine(service, policy, clock=self.clock)
                actions = engine.scan(T0 + timedelta(hours=2))
                self.assertEqual(len(actions), 1)
                self.assertEqual(actions[0].action_type, EscalationActionType.EXPIRE)
                self.assertEqual(actions[0].target_state, target)

    def test_expiry_leave_produces_no_action(self) -> None:
        open_request(self.service, expires_in=timedelta(hours=2))
        policy = EscalationPolicy(
            expiry_action=ExpiryAction.LEAVE,
            max_reminders=0,
            max_escalations=0,
        )
        engine = EscalationEngine(self.service, policy, clock=self.clock)
        self.assertEqual(engine.scan(T0 + timedelta(hours=2)), ())

    def test_apply_auto_reject_expiry_sets_rejected_state(self) -> None:
        request = open_request(self.service, expires_in=timedelta(hours=2))
        policy = EscalationPolicy(
            expiry_action=ExpiryAction.AUTO_REJECT,
            max_reminders=0,
            max_escalations=0,
        )
        engine = EscalationEngine(self.service, policy, clock=self.clock)
        moment = T0 + timedelta(hours=2)
        engine.apply(engine.scan(moment), lambda action: None, now=moment)
        updated = self.service.get(request.request_id)
        self.assertEqual(updated.state, ApprovalState.REJECTED)
        self.assertEqual(updated.expired_at, moment)
        self.assertEqual(updated.version, 2)

    def test_apply_auto_approve_expiry_sets_approved_state(self) -> None:
        request = open_request(self.service, expires_in=timedelta(hours=2))
        policy = EscalationPolicy(
            expiry_action=ExpiryAction.AUTO_APPROVE,
            max_reminders=0,
            max_escalations=0,
        )
        engine = EscalationEngine(self.service, policy, clock=self.clock)
        moment = T0 + timedelta(hours=2)
        engine.apply(engine.scan(moment), lambda action: None, now=moment)
        self.assertEqual(self.service.get(request.request_id).state, ApprovalState.APPROVED)

    def test_apply_expiry_emits_expired_and_decided_events(self) -> None:
        events: list[ApprovalAuditEvent] = []
        self.service.add_audit_listener(events.append)
        open_request(self.service, expires_in=timedelta(hours=2))
        policy = EscalationPolicy(
            expiry_action=ExpiryAction.AUTO_REJECT,
            max_reminders=0,
            max_escalations=0,
        )
        engine = EscalationEngine(self.service, policy, clock=self.clock)
        moment = T0 + timedelta(hours=2)
        engine.apply(engine.scan(moment), lambda action: None, now=moment)
        self.assertEqual(
            [event.event_type for event in events],
            [AuditEventType.CREATED, AuditEventType.EXPIRED, AuditEventType.DECIDED],
        )

    def test_scan_ignores_terminal_requests(self) -> None:
        open_request(self.service, expires_in=timedelta(minutes=30))
        self.service.decide("req-1", "bob", Verdict.APPROVE)
        engine = EscalationEngine(self.service, EscalationPolicy(), clock=self.clock)
        self.assertEqual(engine.scan(T0 + timedelta(hours=100)), ())

    def test_apply_stale_action_raises_version_conflict(self) -> None:
        open_request(self.service)
        engine = EscalationEngine(self.service, EscalationPolicy(), clock=self.clock)
        actions = engine.scan(T0 + timedelta(hours=1))
        self.service.decide("req-1", "bob", Verdict.APPROVE)
        with self.assertRaises(ApprovalVersionConflictError):
            engine.apply(actions, lambda action: None, now=T0 + timedelta(hours=1))

    def test_apply_rejects_invalid_notifier_and_actions(self) -> None:
        engine = EscalationEngine(self.service)
        with self.assertRaises(TypeError):
            engine.apply((), "not-callable")  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            engine.apply(("bad-action",), lambda action: None)  # type: ignore[arg-type]

    def test_scan_order_is_deterministic_by_creation(self) -> None:
        open_request(self.service, request_id="req-z")
        self.clock.advance(minutes=1)
        open_request(self.service, request_id="req-a")
        engine = EscalationEngine(self.service, EscalationPolicy(), clock=self.clock)
        actions = engine.scan(T0 + timedelta(hours=2))
        self.assertEqual([action.request_id for action in actions], ["req-z", "req-a"])

    def test_engine_defaults_and_constructor_validation(self) -> None:
        engine = EscalationEngine(self.service)
        self.assertEqual(engine.policy, EscalationPolicy())
        with self.assertRaises(TypeError):
            EscalationEngine(object())  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            EscalationEngine(self.service, policy="bad")  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            EscalationEngine(self.service, clock=object())  # type: ignore[arg-type]


class DelegationTests(unittest.TestCase):
    def test_delegate_validation(self) -> None:
        with self.assertRaises(EscalationValidationError):
            Delegate("alice", "alice")
        with self.assertRaises(EscalationValidationError):
            Delegate(
                "alice",
                "bob",
                starts_at=T0 + timedelta(hours=1),
                ends_at=T0,
            )

    def test_delegate_window_boundaries_are_start_inclusive_end_exclusive(self) -> None:
        rule = Delegate(
            "alice",
            "bob",
            starts_at=T0,
            ends_at=T0 + timedelta(hours=1),
        )
        self.assertTrue(rule.is_active(T0))
        self.assertTrue(rule.is_active(T0 + timedelta(minutes=59)))
        self.assertFalse(rule.is_active(T0 + timedelta(hours=1)))
        self.assertFalse(rule.is_active(T0 - timedelta(seconds=1)))

    def test_delegate_scope_matches_tenant_and_workflow(self) -> None:
        rule = Delegate(
            "alice",
            "bob",
            tenant_id="tenant-a",
            workflow_id="wf-a",
        )
        self.assertTrue(rule.is_active(T0, tenant_id="tenant-a", workflow_id="wf-a"))
        self.assertFalse(rule.is_active(T0, tenant_id="tenant-b", workflow_id="wf-a"))
        self.assertFalse(rule.is_active(T0, tenant_id="tenant-a", workflow_id="wf-b"))
        self.assertFalse(rule.is_active(T0))

    def test_disabled_delegate_is_inactive(self) -> None:
        rule = Delegate("alice", "bob", enabled=False)
        self.assertFalse(rule.is_active(T0))

    def test_out_of_office_validation_and_alias(self) -> None:
        self.assertIs(OutOfOfficeWindow, OutOfOffice)
        with self.assertRaises(EscalationValidationError):
            OutOfOffice("alice", "alice", T0, T0 + timedelta(hours=1))
        with self.assertRaises(EscalationValidationError):
            OutOfOffice("alice", "bob", T0, T0)

    def test_out_of_office_boundaries(self) -> None:
        window = OutOfOffice("alice", "bob", T0, T0 + timedelta(hours=2))
        self.assertTrue(window.is_active(T0))
        self.assertTrue(window.is_active(T0 + timedelta(hours=1, minutes=59)))
        self.assertFalse(window.is_active(T0 + timedelta(hours=2)))
        self.assertFalse(window.is_active(T0 - timedelta(seconds=1)))

    def test_out_of_office_overrides_delegate_rule(self) -> None:
        resolver = DelegationResolver(
            [Delegate("alice", "bob")],
            out_of_office=[OutOfOffice("alice", "carol", T0, T0 + timedelta(hours=1))],
        )
        self.assertEqual(resolver.resolve("alice", now=T0), "carol")
        self.assertEqual(
            resolver.resolve("alice", now=T0 + timedelta(hours=2)),
            "bob",
        )

    def test_resolve_returns_none_without_active_rule(self) -> None:
        resolver = DelegationResolver()
        self.assertIsNone(resolver.resolve("alice", now=T0))

    def test_resolve_follows_delegation_chain(self) -> None:
        resolver = DelegationResolver(
            [Delegate("alice", "bob"), Delegate("bob", "carol")]
        )
        self.assertEqual(resolver.resolve("alice", now=T0), "carol")

    def test_resolve_cycle_terminates(self) -> None:
        resolver = DelegationResolver(
            [Delegate("alice", "bob"), Delegate("bob", "alice")]
        )
        self.assertIn(resolver.resolve("alice", now=T0), {"alice", "bob"})

    def test_resolve_approvers_deduplicates_preserving_order(self) -> None:
        resolver = DelegationResolver([Delegate("alice", "bob")])
        resolved = resolver.resolve_approvers(("alice", "bob", "carol"), now=T0)
        self.assertEqual(resolved, ("bob", "carol"))

    def test_latest_added_rule_wins(self) -> None:
        resolver = DelegationResolver([Delegate("alice", "bob")])
        resolver.add_delegate(Delegate("alice", "carol"))
        self.assertEqual(resolver.resolve("alice", now=T0), "carol")
        self.assertEqual(len(resolver.rules), 2)

    def test_resolver_add_out_of_office_and_properties(self) -> None:
        resolver = DelegationResolver(clock=FakeClock())
        window = OutOfOffice("alice", "bob", T0, T0 + timedelta(hours=1))
        resolver.add_out_of_office(window)
        self.assertEqual(resolver.out_of_office_windows, (window,))
        self.assertTrue(resolver.is_out_of_office("alice"))
        self.assertFalse(resolver.is_available("alice"))
        self.assertTrue(resolver.is_available("carol"))

    def test_service_delegated_approver_is_authorized(self) -> None:
        clock = FakeClock()
        resolver = DelegationResolver(
            [Delegate("alice", "dave", starts_at=T0, ends_at=T0 + timedelta(hours=2))],
            clock=clock,
        )
        service = ApprovalService(clock=clock, delegation_resolver=resolver)
        open_request(service, approver_users=("alice",))
        updated = service.decide("req-1", "dave", Verdict.APPROVE)
        self.assertEqual(updated.state, ApprovalState.APPROVED)

    def test_service_original_approver_is_denied_while_delegated(self) -> None:
        clock = FakeClock()
        resolver = DelegationResolver(
            [Delegate("alice", "dave", starts_at=T0, ends_at=T0 + timedelta(hours=2))],
            clock=clock,
        )
        service = ApprovalService(clock=clock, delegation_resolver=resolver)
        open_request(service, approver_users=("alice",))
        with self.assertRaises(ApprovalAuthorizationError):
            service.decide("req-1", "alice", Verdict.APPROVE)

    def test_service_delegation_ends_with_window(self) -> None:
        clock = FakeClock()
        resolver = DelegationResolver(
            [Delegate("alice", "dave", starts_at=T0, ends_at=T0 + timedelta(hours=2))],
            clock=clock,
        )
        service = ApprovalService(clock=clock, delegation_resolver=resolver)
        open_request(service, approver_users=("alice",), expires_in=timedelta(hours=10))
        clock.advance(hours=3)
        with self.assertRaises(ApprovalAuthorizationError):
            service.decide("req-1", "dave", Verdict.APPROVE)
        updated = service.decide("req-1", "alice", Verdict.APPROVE)
        self.assertEqual(updated.state, ApprovalState.APPROVED)

    def test_service_out_of_office_routes_to_delegate(self) -> None:
        clock = FakeClock()
        resolver = DelegationResolver(
            out_of_office=[OutOfOffice("alice", "dave", T0, T0 + timedelta(hours=2))],
            clock=clock,
        )
        service = ApprovalService(clock=clock, delegation_resolver=resolver)
        open_request(service, approver_users=("alice",))
        updated = service.decide("req-1", "dave", Verdict.APPROVE)
        self.assertEqual(updated.state, ApprovalState.APPROVED)

    def test_service_delegated_inbox_routes_to_delegate(self) -> None:
        clock = FakeClock()
        resolver = DelegationResolver(
            [Delegate("alice", "dave", starts_at=T0, ends_at=T0 + timedelta(hours=2))],
            clock=clock,
        )
        service = ApprovalService(clock=clock, delegation_resolver=resolver)
        open_request(service, approver_users=("alice",))
        self.assertEqual(
            [request.request_id for request in service.pending_for_user("dave")],
            ["req-1"],
        )
        self.assertEqual(service.pending_for_user("alice"), [])

    def test_service_delegation_honors_tenant_scope(self) -> None:
        clock = FakeClock()
        resolver = DelegationResolver(
            [
                Delegate(
                    "alice",
                    "dave",
                    tenant_id="tenant-a",
                    starts_at=T0,
                    ends_at=T0 + timedelta(hours=2),
                )
            ],
            clock=clock,
        )
        service = ApprovalService(clock=clock, delegation_resolver=resolver)
        open_request(service, approver_users=("alice",), tenant_id="tenant-b")
        with self.assertRaises(ApprovalAuthorizationError):
            service.decide("req-1", "dave", Verdict.APPROVE)
        updated = service.decide("req-1", "alice", Verdict.APPROVE)
        self.assertEqual(updated.state, ApprovalState.APPROVED)

    def test_resolver_is_thread_safe_for_reads(self) -> None:
        resolver = DelegationResolver([Delegate("alice", "dave")])

        def resolve_once(_: int) -> str | None:
            return resolver.resolve("alice", now=T0)

        with ThreadPoolExecutor(max_workers=8) as executor:
            results = list(executor.map(resolve_once, range(32)))
        self.assertEqual(set(results), {"dave"})


if __name__ == "__main__":
    unittest.main()
