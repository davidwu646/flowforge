import json
import unittest
from datetime import datetime, timedelta, timezone

from flowforge.forms import (
    AssigneeType,
    AssignmentValidationError,
    FormError,
    FormField,
    FormSchema,
    FormSchemaError,
    FormSchemaNotFoundError,
    FormService,
    FormStateError,
    FormStats,
    FormTaskNotFoundError,
    FormTaskStatus,
    STATE_FORMAT,
    STATE_SCHEMA_VERSION,
    SubmissionImmutableError,
    SubmissionStateError,
)


CREATED = datetime(2024, 1, 1, 12, 0, tzinfo=timezone.utc)


class FakeClock:
    def __init__(self, current=CREATED):
        self.current = current

    def now(self):
        return self.current


def make_schema(version=1, *, with_when=False, title=None):
    fields = [
        FormField(name="name", label="Name", required=True),
        FormField(name="score", label="Score", type="number"),
    ]
    if with_when:
        fields.append(FormField(name="when", label="When", type="datetime"))
    return FormSchema(
        id="demo",
        title=title or f"Demo v{version}",
        version=version,
        fields=tuple(fields),
    )


def make_service(clock=None):
    clock = clock or FakeClock()
    return FormService(clock=clock), clock


def create_task(service, task_id="t1", *, assignee="alice", at=CREATED, **kwargs):
    return service.create_task("demo", assignee, task_id=task_id, at=at, **kwargs)


class FormServiceTests(unittest.TestCase):
    def test_register_and_get_latest_schema(self):
        service, _ = make_service()
        v1 = make_schema(1)
        v2 = make_schema(2)
        self.assertIs(service.register_schema(v1), v1)
        self.assertIs(service.register_schema(v2), v2)
        self.assertIs(service.get_schema("demo"), v2)
        self.assertIs(service.get_schema("demo", version=1), v1)
        self.assertEqual(service.list_schemas(), (v1, v2))
        self.assertEqual(service.list_schemas("demo"), (v1, v2))
        self.assertEqual(service.list_schemas("missing"), ())

    def test_register_duplicate_version_and_bad_schema(self):
        service, _ = make_service()
        service.register_schema(make_schema(1))
        with self.assertRaises(FormSchemaError) as ctx:
            service.register_schema(make_schema(1))
        self.assertEqual(ctx.exception.reason, "duplicate_version")
        with self.assertRaises(FormSchemaError):
            service.register_schema(object())

    def test_list_schemas_sorted_by_id_and_version(self):
        service, _ = make_service()
        z1 = FormSchema(id="zeta", title="Z", version=1, fields=(FormField(name="x", label="X"),))
        a2 = FormSchema(id="alpha", title="A2", version=2, fields=(FormField(name="x", label="X"),))
        a1 = FormSchema(id="alpha", title="A1", version=1, fields=(FormField(name="x", label="X"),))
        for schema in (z1, a2, a1):
            service.register_schema(schema)
        self.assertEqual(service.list_schemas(), (a1, a2, z1))

    def test_get_missing_schema(self):
        service, _ = make_service()
        with self.assertRaises(FormSchemaNotFoundError) as ctx:
            service.get_schema("nope")
        self.assertEqual(ctx.exception.schema_id, "nope")
        service.register_schema(make_schema(1))
        with self.assertRaises(FormSchemaNotFoundError):
            service.get_schema("demo", version=9)

    def test_create_task_pins_version_and_generates_id(self):
        service, _ = make_service()
        v1, v2 = make_schema(1), make_schema(2)
        service.register_schema(v1)
        service.register_schema(v2)
        pinned = create_task(service, schema_version=1)
        latest = create_task(service, task_id="t2")
        self.assertEqual(pinned.schema_version, 1)
        self.assertEqual(latest.schema_version, 2)
        self.assertEqual(pinned.status, FormTaskStatus.PENDING)
        self.assertEqual(pinned.history[-1].action.value, "created")
        auto = service.create_task("demo", "bob", at=CREATED)
        self.assertTrue(auto.task_id.startswith("frm_"))
        self.assertEqual(len(auto.task_id), 36)

    def test_create_task_duplicate_and_missing_schema(self):
        service, _ = make_service()
        service.register_schema(make_schema(1))
        create_task(service)
        with self.assertRaises(FormError):
            create_task(service)
        with self.assertRaises(FormSchemaNotFoundError):
            service.create_task("missing", "alice")

    def test_create_task_validation(self):
        service, _ = make_service()
        service.register_schema(make_schema(1))
        with self.assertRaises(AssignmentValidationError):
            create_task(service, due_at=CREATED)
        with self.assertRaises(AssignmentValidationError):
            create_task(service, assignee="bad user")
        with self.assertRaises(AssignmentValidationError):
            create_task(service, task_id="bad id")
        with self.assertRaises(AssignmentValidationError):
            create_task(service, assignee_type="team")

    def test_claim_and_save_draft_through_service(self):
        service, _ = make_service()
        service.register_schema(make_schema(1))
        create_task(service, assignee="group:ops", assignee_type="group")
        claimed = service.claim("t1", "bob", at=CREATED + timedelta(minutes=1))
        self.assertEqual(claimed.assignee, "bob")
        self.assertEqual(claimed.status, FormTaskStatus.IN_PROGRESS)
        draft = service.save_draft("t1", {"name": "Ada"}, "bob", at=CREATED + timedelta(minutes=2))
        self.assertEqual(dict(draft.values), {"name": "Ada"})
        self.assertIs(service.get_task("t1").status, FormTaskStatus.IN_PROGRESS)

    def test_submit_and_approve_flow(self):
        service, _ = make_service()
        service.register_schema(make_schema(1))
        create_task(service)
        submitted = service.submit("t1", {"name": "Ada"}, "alice", at=CREATED + timedelta(minutes=1))
        self.assertIs(submitted.status, FormTaskStatus.SUBMITTED)
        approved = service.approve("t1", "manager", comment="ok", at=CREATED + timedelta(minutes=2))
        self.assertIs(approved.status, FormTaskStatus.APPROVED)
        self.assertEqual(approved.decision_comment, "ok")
        self.assertEqual(approved.history[-1].actor, "manager")

    def test_reject_flow(self):
        service, _ = make_service()
        service.register_schema(make_schema(1))
        create_task(service)
        service.submit("t1", {"name": "Ada"}, "alice")
        rejected = service.reject("t1", "manager", comment="incomplete")
        self.assertIs(rejected.status, FormTaskStatus.REJECTED)
        self.assertEqual(rejected.decision_comment, "incomplete")

    def test_cancel_and_expire_flow(self):
        service, _ = make_service()
        service.register_schema(make_schema(1))
        create_task(service, "t1")
        create_task(service, "t2")
        cancelled = service.cancel("t1", "manager", note="duplicate")
        self.assertIs(cancelled.status, FormTaskStatus.CANCELLED)
        expired = service.expire("t2", at=CREATED + timedelta(hours=3))
        self.assertIs(expired.status, FormTaskStatus.EXPIRED)

    def test_illegal_mutation_leaves_state_unchanged(self):
        service, _ = make_service()
        service.register_schema(make_schema(1))
        create_task(service)
        with self.assertRaises(SubmissionStateError):
            service.approve("t1", "manager")
        self.assertIs(service.get_task("t1").status, FormTaskStatus.PENDING)
        service.submit("t1", {"name": "Ada"}, "alice")
        with self.assertRaises(SubmissionImmutableError):
            service.save_draft("t1", {"name": "Grace"}, "alice")
        self.assertEqual(service.get_task("t1").values, {"name": "Ada"})

    def test_missing_task_mutations(self):
        service, _ = make_service()
        with self.assertRaises(FormTaskNotFoundError):
            service.get_task("missing")
        calls = [
            lambda: service.claim("missing", "alice"),
            lambda: service.save_draft("missing", {}, "alice"),
            lambda: service.submit("missing", {}, "alice"),
            lambda: service.approve("missing", "manager"),
            lambda: service.reject("missing", "manager"),
            lambda: service.cancel("missing", "manager"),
            lambda: service.expire("missing"),
            lambda: service.delegate("missing", "bob", "alice"),
        ]
        for call in calls:
            with self.subTest(call=call):
                with self.assertRaises(FormTaskNotFoundError):
                    call()

    def test_get_task_escalates_and_persists(self):
        service, _ = make_service()
        service.register_schema(make_schema(1))
        create_task(service, due_at=CREATED + timedelta(hours=1), escalation_threshold=timedelta(hours=1))
        self.assertFalse(service.get_task("t1", now=CREATED + timedelta(hours=1, minutes=59)).escalated)
        escalated = service.get_task("t1", now=CREATED + timedelta(hours=2))
        self.assertTrue(escalated.escalated)
        self.assertEqual(escalated.history[-1].action.value, "escalated")
        self.assertTrue(service.snapshot()[0].escalated)

    def test_expire_due_boundary_and_order(self):
        service, _ = make_service()
        service.register_schema(make_schema(1))
        create_task(service, "t-b", due_at=CREATED + timedelta(hours=1))
        create_task(service, "t-a", due_at=CREATED + timedelta(hours=1))
        create_task(service, "t-c", due_at=CREATED + timedelta(hours=2))
        self.assertEqual(service.expire_due(now=CREATED + timedelta(minutes=59)), ())
        expired = service.expire_due(now=CREATED + timedelta(hours=1))
        self.assertEqual([task.task_id for task in expired], ["t-a", "t-b"])
        self.assertIs(service.get_task("t-c").status, FormTaskStatus.PENDING)
        self.assertEqual(service.expire_due(now=CREATED + timedelta(hours=5))[0].task_id, "t-c")
        self.assertEqual(service.expire_due(now=CREATED + timedelta(hours=6)), ())

    def test_delegate_through_service(self):
        service, _ = make_service()
        service.register_schema(make_schema(1))
        create_task(service)
        delegated = service.delegate("t1", "bob", "alice", note="handoff")
        self.assertEqual(delegated.assignee, "bob")
        self.assertEqual(delegated.delegated_from, "alice")
        self.assertEqual(service.get_task("t1").assignee, "bob")

    def test_list_tasks_filters(self):
        service, _ = make_service()
        service.register_schema(make_schema(1))
        service.register_schema(make_schema(2))
        create_task(service, "t1", assignee="alice", schema_version=1)
        create_task(service, "t2", assignee="bob", schema_version=1)
        create_task(service, "t3", assignee="alice", schema_version=2)
        service.save_draft("t2", {"name": "Bob"}, "bob")
        service.submit("t1", {"name": "Alice"}, "alice")
        self.assertEqual([t.task_id for t in service.list_tasks(assignee="alice")], ["t1", "t3"])
        self.assertEqual([t.task_id for t in service.list_tasks(status="submitted")], ["t1"])
        self.assertEqual([t.task_id for t in service.list_tasks(status=["pending", "in_progress"])], ["t2", "t3"])
        self.assertEqual([t.task_id for t in service.list_tasks(schema_id="demo", schema_version=2)], ["t3"])
        self.assertEqual([t.task_id for t in service.list_tasks(schema_version=1)], ["t1", "t2"])

    def test_list_tasks_overdue_filter_and_escalation_refresh(self):
        service, _ = make_service()
        service.register_schema(make_schema(1))
        create_task(service, "t-due", due_at=CREATED + timedelta(hours=1), escalation_threshold=timedelta(hours=1))
        create_task(service, "t-later", due_at=CREATED + timedelta(hours=5))
        now = CREATED + timedelta(hours=2)
        overdue = service.list_tasks(overdue=True, now=now)
        self.assertEqual([t.task_id for t in overdue], ["t-due"])
        self.assertTrue(overdue[0].escalated)
        self.assertEqual([t.task_id for t in service.list_tasks(overdue=False, now=now)], ["t-later"])
        self.assertTrue(service.get_task("t-due", now=now).escalated)

    def test_stats_empty(self):
        service, _ = make_service()
        stats = service.stats()
        self.assertEqual(stats.total, 0)
        self.assertIsNone(stats.median_completion_seconds)
        self.assertIsNone(stats.median_completion_time)
        self.assertEqual(stats.overdue_count, 0)
        self.assertEqual(stats.escalated_count, 0)
        self.assertEqual(set(stats.counts_by_status), set(FormTaskStatus))
        self.assertTrue(all(value == 0 for value in stats.counts_by_status.values()))

    def test_stats_counts_and_median_completion(self):
        service, _ = make_service()
        service.register_schema(make_schema(1))
        create_task(service, "t1")
        service.submit("t1", {"name": "A"}, "alice", at=CREATED + timedelta(seconds=10))
        service.create_task("demo", "bob", task_id="t2", at=CREATED + timedelta(seconds=1))
        service.submit("t2", {"name": "B"}, "bob", at=CREATED + timedelta(seconds=31))
        service.create_task("demo", "carol", task_id="t3", at=CREATED + timedelta(seconds=2))
        stats = service.stats()
        self.assertEqual(stats.total, 3)
        self.assertEqual(stats.counts_by_status[FormTaskStatus.PENDING], 1)
        self.assertEqual(stats.counts_by_status[FormTaskStatus.SUBMITTED], 2)
        self.assertEqual(stats.median_completion_seconds, 20.0)
        self.assertEqual(stats.median_completion_time, timedelta(seconds=20))

    def test_stats_overdue_and_escalated(self):
        service, _ = make_service()
        service.register_schema(make_schema(1))
        create_task(service, "t1", due_at=CREATED + timedelta(hours=1), escalation_threshold=timedelta(hours=1))
        create_task(service, "t2", due_at=CREATED + timedelta(hours=5))
        create_task(service, "t3")
        service.submit("t3", {"name": "C"}, "alice")
        service.approve("t3", "manager")
        stats = service.stats(now=CREATED + timedelta(hours=2))
        self.assertEqual(stats.overdue_count, 1)
        self.assertEqual(stats.escalated_count, 1)
        self.assertEqual(stats.counts_by_status[FormTaskStatus.PENDING], 2)
        self.assertEqual(stats.counts_by_status[FormTaskStatus.APPROVED], 1)

    def test_form_stats_to_dict(self):
        stats = FormStats(
            total=2,
            counts_by_status={FormTaskStatus.PENDING: 1},
            median_completion_seconds=12.5,
            overdue_count=1,
            escalated_count=0,
        )
        payload = stats.to_dict()
        self.assertEqual(payload["total"], 2)
        self.assertEqual(payload["median_completion_seconds"], 12.5)
        self.assertEqual(payload["counts_by_status"]["pending"], 1)
        self.assertEqual(payload["counts_by_status"]["approved"], 0)
        self.assertEqual(set(payload["counts_by_status"]), {s.value for s in FormTaskStatus})
        self.assertEqual(stats.median_completion_time, timedelta(seconds=12.5))

    def test_export_state_structure_and_json(self):
        service, _ = make_service()
        service.register_schema(make_schema(1, title="Café"))
        create_task(service)
        state = service.export_state()
        self.assertEqual(state["format"], STATE_FORMAT)
        self.assertEqual(state["schema_version"], STATE_SCHEMA_VERSION)
        self.assertEqual(len(state["schemas"]), 1)
        self.assertEqual(len(state["tasks"]), 1)
        text = service.export_state_json(indent=2)
        self.assertIn("Café", text)
        self.assertEqual(json.loads(text), state)
        self.assertEqual(service.export_state_json(), service.export_state_json())

    def test_export_import_roundtrip(self):
        service, _ = make_service()
        service.register_schema(make_schema(1))
        service.register_schema(make_schema(2, with_when=True))
        create_task(service, "t1", schema_version=1)
        service.save_draft("t1", {"name": "Ada"}, "alice", at=CREATED + timedelta(minutes=1))
        create_task(service, "t2", schema_version=2, due_at=CREATED + timedelta(hours=1), escalation_threshold=timedelta(hours=1))
        service.submit("t2", {"name": "Grace", "when": "2024-01-02T03:04:05Z"}, "alice", at=CREATED + timedelta(minutes=2))
        service.approve("t2", "manager", comment="ok", at=CREATED + timedelta(minutes=3))
        create_task(service, "t3", schema_version=1, due_at=CREATED + timedelta(hours=1), escalation_threshold=timedelta(hours=1))
        service.get_task("t3", now=CREATED + timedelta(hours=2))
        payload = service.export_state_json()
        restored, _ = make_service()
        restored.import_state(payload)
        self.assertEqual(restored.export_state(), service.export_state())
        self.assertEqual(len(restored), 3)

    def test_import_replace_true_clears_existing(self):
        source, _ = make_service()
        source.register_schema(make_schema(1))
        create_task(source, "t-source")
        payload = source.export_state_json()
        target, _ = make_service()
        target.register_schema(make_schema(1))
        create_task(target, "t-old")
        target.import_state(payload)
        self.assertEqual([task.task_id for task in target.snapshot()], ["t-source"])

    def test_import_replace_false_merges_and_is_atomic(self):
        target, _ = make_service()
        target.register_schema(make_schema(1))
        create_task(target, "t1")
        source, _ = make_service()
        source.register_schema(make_schema(2))
        create_task(source, "t2", schema_version=2)
        target.import_state(source.export_state(), replace=False)
        self.assertEqual({t.task_id for t in target.snapshot()}, {"t1", "t2"})
        before = target.export_state()
        duplicate_schema = source.export_state()
        duplicate_schema["schemas"][0]["version"] = 1
        duplicate_schema["tasks"] = []
        with self.assertRaises(FormStateError) as ctx:
            target.import_state(duplicate_schema, replace=False)
        self.assertEqual(ctx.exception.reason, "duplicate_schema")
        self.assertEqual(target.export_state(), before)
        target_task, _ = make_service()
        target_task.register_schema(make_schema(1))
        create_task(target_task, "t1")
        before_task = target_task.export_state()
        duplicate_task = source.export_state()
        duplicate_task["tasks"][0]["task_id"] = "t1"
        with self.assertRaises(FormStateError) as ctx:
            target_task.import_state(duplicate_task, replace=False)
        self.assertEqual(ctx.exception.reason, "duplicate_task")
        self.assertEqual(target_task.export_state(), before_task)

    def test_import_corruption_invalid_json_and_root(self):
        service, _ = make_service()
        cases = [
            ("{bad", "invalid_json"),
            (123, "invalid_type"),
            ("[]", "invalid_root"),
        ]
        for payload, reason in cases:
            with self.subTest(payload=payload):
                with self.assertRaises(FormStateError) as ctx:
                    service.import_state(payload)
                self.assertEqual(ctx.exception.reason, reason)

    def test_import_corruption_envelope_fields(self):
        service, _ = make_service()
        base = {"format": STATE_FORMAT, "schema_version": STATE_SCHEMA_VERSION, "schemas": [], "tasks": []}
        cases = [
            (dict(base, extra=1), "unknown_field"),
            (dict(base, format="other"), "unsupported_format"),
            (dict(base, schema_version=2), "unsupported_version"),
            (dict(base, schema_version=True), "unsupported_version"),
            (dict(base, schemas={}), "invalid_state"),
            (dict(base, tasks="nope"), "invalid_state"),
        ]
        for payload, reason in cases:
            with self.subTest(reason=reason, payload=payload):
                with self.assertRaises(FormStateError) as ctx:
                    service.import_state(payload)
                self.assertEqual(ctx.exception.reason, reason)

    def test_import_corruption_schema_entries(self):
        service, _ = make_service()
        bad_schema = {"id": "demo", "title": "Demo", "version": 1, "fields": []}
        payload = {"format": STATE_FORMAT, "schema_version": STATE_SCHEMA_VERSION, "schemas": [bad_schema], "tasks": []}
        with self.assertRaises(FormStateError) as ctx:
            service.import_state(payload)
        self.assertEqual(ctx.exception.reason, "invalid_schema")
        schema = make_schema(1).to_dict()
        payload = {"format": STATE_FORMAT, "schema_version": STATE_SCHEMA_VERSION, "schemas": [schema, schema], "tasks": []}
        with self.assertRaises(FormStateError) as ctx:
            service.import_state(payload)
        self.assertEqual(ctx.exception.reason, "duplicate_schema")

    def test_import_corruption_task_entries(self):
        service, _ = make_service()
        source, _ = make_service()
        source.register_schema(make_schema(1))
        create_task(source, "t1")
        state = source.export_state()
        unknown = json.loads(json.dumps(state))
        unknown["tasks"][0]["schema_version"] = 99
        with self.assertRaises(FormStateError) as ctx:
            service.import_state(unknown)
        self.assertEqual(ctx.exception.reason, "unknown_schema")
        duplicate = json.loads(json.dumps(state))
        duplicate["tasks"].append(duplicate["tasks"][0])
        with self.assertRaises(FormStateError) as ctx:
            service.import_state(duplicate)
        self.assertEqual(ctx.exception.reason, "duplicate_task")
        invalid = json.loads(json.dumps(state))
        invalid["tasks"][0].pop("task_id")
        with self.assertRaises(FormStateError) as ctx:
            service.import_state(invalid)
        self.assertEqual(ctx.exception.reason, "invalid_task")

    def test_import_rejects_submitted_task_without_required_values(self):
        service, _ = make_service()
        source, _ = make_service()
        source.register_schema(make_schema(1))
        create_task(source, "t1")
        state = source.export_state()
        state["tasks"][0].update({"status": "submitted", "values": {}, "submitted_at": CREATED.isoformat()})
        with self.assertRaises(FormStateError) as ctx:
            service.import_state(state)
        self.assertEqual(ctx.exception.reason, "invalid_task")

    def test_import_is_atomic_on_task_failure(self):
        service, _ = make_service()
        service.register_schema(make_schema(1))
        create_task(service, "existing")
        before = service.export_state()
        source, _ = make_service()
        source.register_schema(make_schema(2))
        create_task(source, "new-task", schema_version=2)
        bad = source.export_state()
        bad["tasks"][0]["assignee"] = "bad user"
        with self.assertRaises(FormStateError):
            service.import_state(bad)
        self.assertEqual(service.export_state(), before)

    def test_snapshot_order_and_len(self):
        service, _ = make_service()
        service.register_schema(make_schema(1))
        create_task(service, "t-b", at=CREATED)
        create_task(service, "t-a", at=CREATED)
        service.create_task("demo", "bob", task_id="t-c", at=CREATED + timedelta(seconds=1))
        self.assertEqual([task.task_id for task in service.snapshot()], ["t-a", "t-b", "t-c"])
        self.assertEqual(len(service), 3)

    def test_clock_protocol_and_callable(self):
        clock = FakeClock(CREATED)
        service = FormService(clock=clock)
        self.assertEqual(service.now(), CREATED)
        callable_service = FormService(clock=lambda: CREATED.replace(tzinfo=None))
        self.assertEqual(callable_service.now(), CREATED)
        with self.assertRaises(TypeError):
            FormService(clock=object())

    def test_import_accepts_bytes_and_mapping(self):
        source, _ = make_service()
        source.register_schema(make_schema(1))
        create_task(source)
        payload = source.export_state_json().encode("utf-8")
        target, _ = make_service()
        target.import_state(payload)
        self.assertEqual(target.export_state(), source.export_state())
        target2, _ = make_service()
        target2.import_state(source.export_state())
        self.assertEqual(target2.export_state(), source.export_state())


if __name__ == "__main__":
    unittest.main()
