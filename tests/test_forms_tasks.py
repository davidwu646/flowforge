import unittest
from datetime import datetime, timedelta, timezone

from flowforge.forms import (
    AssigneeType,
    AssignmentConflictError,
    AssignmentValidationError,
    FormField,
    FormSchema,
    FormTask,
    FormTaskStatus,
    SlaStatus,
    SubmissionImmutableError,
    SubmissionStateError,
    SubmissionValidationError,
    TaskAction,
    TaskHistoryEntry,
)


CREATED = datetime(2024, 1, 1, 12, 0, tzinfo=timezone.utc)
SCHEMA = FormSchema(
    id="demo",
    title="Demo",
    fields=(
        FormField(name="name", label="Name", required=True),
        FormField(name="score", label="Score", type="number"),
        FormField(name="kind", label="Kind", type="select", options=("a", "b")),
    ),
)


def make_task(**overrides):
    defaults = {
        "task_id": "task-1",
        "schema": SCHEMA,
        "assignee": "alice",
        "assignee_type": AssigneeType.USER,
        "created_at": CREATED,
        "updated_at": CREATED,
        "due_at": CREATED + timedelta(hours=2),
    }
    defaults.update(overrides)
    return FormTask(**defaults)


class FormTaskTests(unittest.TestCase):
    def test_status_enum_alias_and_values(self):
        self.assertIs(FormTaskStatus, __import__("flowforge.forms", fromlist=["TaskStatus"]).TaskStatus)
        self.assertEqual([s.value for s in FormTaskStatus], [
            "pending", "in_progress", "submitted", "approved", "rejected", "expired", "cancelled",
        ])

    def test_history_entry_validation_and_roundtrip(self):
        entry = TaskHistoryEntry(actor=" alice ", at=CREATED, action="claimed", note="ok", from_status="pending", to_status="in_progress")
        self.assertEqual(entry.actor, "alice")
        self.assertIs(entry.action, TaskAction.CLAIMED)
        self.assertIs(entry.to_status, FormTaskStatus.IN_PROGRESS)
        self.assertEqual(TaskHistoryEntry.from_dict(entry.to_dict()), entry)
        with self.assertRaises(AssignmentValidationError):
            TaskHistoryEntry(actor="", at=CREATED, action="claimed")
        with self.assertRaises(AssignmentValidationError):
            TaskHistoryEntry(actor="a", at="not-a-time", action="claimed")
        with self.assertRaises(AssignmentValidationError):
            TaskHistoryEntry(actor="a", at=CREATED, action="bogus")
        with self.assertRaises(AssignmentValidationError):
            TaskHistoryEntry.from_dict({"actor": "a"})

    def test_task_identifier_and_type_validation(self):
        for kwargs in (
            {"task_id": ""},
            {"task_id": " bad"},
            {"assignee": ""},
            {"assignee": "bad user"},
            {"assignee_type": "team"},
            {"status": "bogus"},
            {"version": 0},
            {"version": True},
            {"values": ["not", "mapping"]},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(AssignmentValidationError):
                    make_task(**kwargs)

    def test_due_at_must_be_after_created_at(self):
        with self.assertRaises(AssignmentValidationError):
            make_task(due_at=CREATED)
        with self.assertRaises(AssignmentValidationError):
            make_task(due_at=CREATED - timedelta(seconds=1))

    def test_threshold_and_ratio_validation(self):
        for ratio in (0, -0.1, 1.1, True, "0.5"):
            with self.subTest(ratio=ratio):
                with self.assertRaises(AssignmentValidationError):
                    make_task(at_risk_ratio=ratio)
        with self.assertRaises(AssignmentValidationError):
            make_task(escalation_threshold=timedelta(seconds=-1))
        with self.assertRaises(AssignmentValidationError):
            make_task(escalated="yes")

    def test_values_are_immutable_mapping(self):
        task = make_task(values={"name": "Ada"})
        with self.assertRaises(TypeError):
            task.values["name"] = "Grace"
        self.assertEqual(task.submitted_values, {"name": "Ada"})

    def test_initial_properties(self):
        task = make_task()
        self.assertTrue(task.is_open)
        self.assertFalse(task.is_terminal)
        self.assertEqual(task.schema_id, "demo")
        self.assertEqual(task.schema_version, 1)
        self.assertEqual(task.status, FormTaskStatus.PENDING)

    def test_claim_group_task(self):
        task = make_task(assignee="group:ops", assignee_type="group")
        claimed = task.claim("bob", at=CREATED + timedelta(minutes=5))
        self.assertIs(claimed.status, FormTaskStatus.IN_PROGRESS)
        self.assertEqual(claimed.assignee, "bob")
        self.assertIs(claimed.assignee_type, AssigneeType.USER)
        self.assertEqual(claimed.claimed_by, "bob")
        self.assertEqual(claimed.version, task.version + 1)
        self.assertEqual(claimed.history[-1].action, TaskAction.CLAIMED)
        self.assertEqual(claimed.history[-1].actor, "bob")
        self.assertIs(claimed.history[-1].from_status, FormTaskStatus.PENDING)
        self.assertIs(claimed.history[-1].to_status, FormTaskStatus.IN_PROGRESS)

    def test_claim_user_task_conflicts(self):
        with self.assertRaises(AssignmentConflictError):
            make_task().claim("alice")

    def test_claim_non_pending_is_illegal(self):
        task = make_task(assignee="group:ops", assignee_type="group").claim("bob")
        with self.assertRaises(SubmissionStateError):
            task.claim("carol")

    def test_claim_invalid_actor(self):
        task = make_task(assignee="group:ops", assignee_type="group")
        with self.assertRaises(AssignmentValidationError):
            task.claim("bad actor")

    def test_save_draft_partial_validation(self):
        task = make_task()
        draft = task.save_draft({"score": 2}, "alice", at=CREATED + timedelta(minutes=1))
        self.assertIs(draft.status, FormTaskStatus.IN_PROGRESS)
        self.assertEqual(dict(draft.values), {"score": 2.0})
        self.assertEqual(draft.history[-1].action, TaskAction.DRAFT_SAVED)
        self.assertEqual(draft.history[-1].to_status, FormTaskStatus.IN_PROGRESS)

    def test_save_draft_enforces_user_assignee(self):
        with self.assertRaises(AssignmentConflictError):
            make_task().save_draft({"name": "Ada"}, "bob")

    def test_save_draft_group_task_allows_any_actor(self):
        task = make_task(assignee="group:ops", assignee_type="group")
        draft = task.save_draft({"name": "Ada"}, "bob")
        self.assertEqual(draft.assignee, "group:ops")
        self.assertIs(draft.assignee_type, AssigneeType.GROUP)

    def test_save_draft_rejects_invalid_values(self):
        with self.assertRaises(SubmissionValidationError):
            make_task().save_draft({"score": "bad"}, "alice")

    def test_save_draft_after_submission_is_immutable(self):
        submitted = make_task().submit({"name": "Ada"}, "alice")
        with self.assertRaises(SubmissionImmutableError):
            submitted.save_draft({"name": "Grace"}, "alice")

    def test_submit_requires_complete_valid_values(self):
        with self.assertRaises(SubmissionValidationError):
            make_task().submit({}, "alice")
        with self.assertRaises(AssignmentConflictError):
            make_task().submit({"name": "Ada"}, "bob")

    def test_submit_success_sets_timestamps_and_history(self):
        submitted = make_task().submit({"name": "Ada"}, "alice", at=CREATED + timedelta(minutes=3))
        self.assertIs(submitted.status, FormTaskStatus.SUBMITTED)
        self.assertEqual(submitted.values, {"name": "Ada"})
        self.assertEqual(submitted.submitted_at, CREATED + timedelta(minutes=3))
        self.assertEqual(submitted.history[-1].action, TaskAction.SUBMITTED)
        self.assertTrue(submitted.is_terminal is False)

    def test_submit_illegal_after_submission(self):
        submitted = make_task().submit({"name": "Ada"}, "alice")
        with self.assertRaises(SubmissionImmutableError):
            submitted.submit({"name": "Grace"}, "alice")

    def test_approve_requires_submitted_state(self):
        with self.assertRaises(SubmissionStateError):
            make_task().approve("manager")
        with self.assertRaises(SubmissionStateError):
            make_task().reject("manager")

    def test_approve_sets_decision_and_history(self):
        submitted = make_task().submit({"name": "Ada"}, "alice", at=CREATED + timedelta(minutes=1))
        approved = submitted.approve("manager", comment="looks good", at=CREATED + timedelta(minutes=2))
        self.assertIs(approved.status, FormTaskStatus.APPROVED)
        self.assertEqual(approved.decision_comment, "looks good")
        self.assertEqual(approved.decided_at, CREATED + timedelta(minutes=2))
        self.assertTrue(approved.is_terminal)
        self.assertEqual(approved.history[-1].action, TaskAction.APPROVED)
        self.assertEqual(approved.history[-1].actor, "manager")
        self.assertEqual(approved.history[-1].note, "looks good")

    def test_reject_sets_decision_and_history(self):
        submitted = make_task().submit({"name": "Ada"}, "alice")
        rejected = submitted.reject("manager", comment="missing info")
        self.assertIs(rejected.status, FormTaskStatus.REJECTED)
        self.assertEqual(rejected.decision_comment, "missing info")
        self.assertEqual(rejected.history[-1].action, TaskAction.REJECTED)
        with self.assertRaises(SubmissionStateError):
            rejected.approve("manager")

    def test_expire_open_and_submitted_tasks(self):
        pending = make_task().expire(at=CREATED + timedelta(minutes=1))
        self.assertIs(pending.status, FormTaskStatus.EXPIRED)
        self.assertEqual(pending.history[-1].action, TaskAction.EXPIRED)
        submitted = make_task().submit({"name": "Ada"}, "alice").expire()
        self.assertIs(submitted.status, FormTaskStatus.EXPIRED)

    def test_expire_terminal_task_is_illegal(self):
        approved = make_task().submit({"name": "Ada"}, "alice").approve("manager")
        with self.assertRaises(SubmissionStateError):
            approved.expire()

    def test_cancel_nonterminal_and_terminal(self):
        cancelled = make_task().cancel("manager", note="no longer needed")
        self.assertIs(cancelled.status, FormTaskStatus.CANCELLED)
        self.assertEqual(cancelled.history[-1].action, TaskAction.CANCELLED)
        self.assertEqual(cancelled.history[-1].note, "no longer needed")
        with self.assertRaises(SubmissionStateError):
            cancelled.cancel("manager")

    def test_delegate_open_task_audit(self):
        delegated = make_task().delegate("bob", "alice", note="vacation", at=CREATED + timedelta(minutes=4))
        self.assertEqual(delegated.assignee, "bob")
        self.assertIs(delegated.assignee_type, AssigneeType.USER)
        self.assertEqual(delegated.delegated_from, "alice")
        self.assertIs(delegated.status, FormTaskStatus.PENDING)
        self.assertIsNone(delegated.claimed_by)
        entry = delegated.history[-1]
        self.assertIs(entry.action, TaskAction.DELEGATED)
        self.assertEqual(entry.actor, "alice")
        self.assertEqual(entry.note, "delegated from alice: vacation")
        self.assertIs(entry.from_status, FormTaskStatus.PENDING)
        self.assertIs(entry.to_status, FormTaskStatus.PENDING)

    def test_delegate_in_progress_sets_claimed_by_target(self):
        started = make_task().save_draft({"name": "Ada"}, "alice")
        delegated = started.delegate("bob", "alice")
        self.assertEqual(delegated.claimed_by, "bob")
        self.assertEqual(delegated.history[-1].note, "delegated from alice")

    def test_delegate_conflicts_and_illegal_states(self):
        with self.assertRaises(AssignmentConflictError):
            make_task().delegate("alice", "alice")
        submitted = make_task().submit({"name": "Ada"}, "alice")
        with self.assertRaises(SubmissionStateError):
            submitted.delegate("bob", "alice")
        with self.assertRaises(AssignmentValidationError):
            make_task().delegate("bob", "alice", note="x" * 2001)

    def test_sla_without_due_or_terminal(self):
        no_due = make_task(due_at=None)
        self.assertIs(no_due.sla_status(CREATED + timedelta(days=2)), SlaStatus.ON_TRACK)
        self.assertFalse(no_due.is_overdue(CREATED + timedelta(days=2)))
        self.assertFalse(no_due.is_escalated(CREATED + timedelta(days=2)))
        approved = make_task().submit({"name": "Ada"}, "alice").approve("manager")
        self.assertIs(approved.sla_status(CREATED + timedelta(days=2)), SlaStatus.ON_TRACK)
        self.assertFalse(approved.is_overdue(CREATED + timedelta(days=2)))
        self.assertFalse(approved.is_escalated(CREATED + timedelta(days=2)))

    def test_sla_at_risk_and_overdue_boundaries(self):
        task = make_task(due_at=CREATED + timedelta(seconds=100), at_risk_ratio=0.8)
        self.assertIs(task.sla_status(CREATED + timedelta(seconds=79)), SlaStatus.ON_TRACK)
        self.assertIs(task.sla_status(CREATED + timedelta(seconds=80)), SlaStatus.AT_RISK)
        self.assertIs(task.sla_status(CREATED + timedelta(seconds=99)), SlaStatus.AT_RISK)
        self.assertIs(task.sla_status(CREATED + timedelta(seconds=100)), SlaStatus.OVERDUE)
        self.assertTrue(task.is_overdue(CREATED + timedelta(seconds=100)))

    def test_escalation_threshold_boundary(self):
        task = make_task(escalation_threshold=timedelta(hours=1))
        due = task.due_at
        self.assertFalse(task.is_escalated(due + timedelta(minutes=59, seconds=59)))
        self.assertTrue(task.is_escalated(due + timedelta(hours=1)))

    def test_with_escalation_is_idempotent_and_audited(self):
        task = make_task(escalation_threshold=timedelta(hours=1))
        due = task.due_at
        before = due + timedelta(minutes=30)
        self.assertIs(task.with_escalation(before), task)
        escalated = task.with_escalation(due + timedelta(hours=1))
        self.assertTrue(escalated.escalated)
        self.assertEqual(escalated.version, task.version + 1)
        self.assertEqual(escalated.updated_at, due + timedelta(hours=1))
        self.assertEqual(escalated.history[-1].action, TaskAction.ESCALATED)
        self.assertEqual(escalated.history[-1].actor, "system")
        self.assertIs(escalated.with_escalation(due + timedelta(hours=5)), escalated)

    def test_task_to_dict_from_dict_roundtrip(self):
        task = (
            make_task(values={"name": "Ada", "score": 2.5})
            .save_draft({"name": "Ada", "score": 2.5}, "alice")
            .submit({"name": "Ada", "score": 2.5}, "alice")
            .approve("manager", comment="ok")
        )
        payload = task.to_dict()
        self.assertEqual(payload["schema_id"], "demo")
        self.assertEqual(payload["status"], "approved")
        restored = FormTask.from_dict(payload, SCHEMA)
        self.assertEqual(restored, task)

    def test_task_from_dict_rejects_bad_shape(self):
        payload = make_task().to_dict()
        with self.assertRaises(AssignmentValidationError):
            FormTask.from_dict({}, SCHEMA)
        bad = dict(payload, schema_version=99)
        with self.assertRaises(AssignmentValidationError):
            FormTask.from_dict(bad, SCHEMA)
        bad = dict(payload, history="not-a-list")
        with self.assertRaises(AssignmentValidationError):
            FormTask.from_dict(bad, SCHEMA)

    def test_task_from_dict_rejects_submitted_task_missing_required_values(self):
        payload = make_task().to_dict()
        payload.update({"status": "submitted", "values": {}, "submitted_at": CREATED.isoformat()})
        with self.assertRaises(SubmissionValidationError):
            FormTask.from_dict(payload, SCHEMA)


if __name__ == "__main__":
    unittest.main()
