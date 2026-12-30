"""End-to-end integration tests for FlowForge v0.7 reliability packages."""

from __future__ import annotations

import json
import unittest
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from flowforge.approvals import (
    REDACTED_VALUE,
    ApprovalPolicy,
    ApprovalService,
    ApprovalState,
    AuditEventType,
    Verdict,
)
from flowforge.calendar import (
    BusinessCalendar,
    CalendarRegistry,
    SlaEventType,
    SlaPolicy,
    SlaService,
    SlaStatus,
    SlaTracker,
    TimeRange,
)
from flowforge.execution import (
    InMemoryResultStore,
    InMemoryTaskSource,
    Priority,
    StaleFencingTokenError,
    TaskResult,
    TaskStatus,
    WorkerConfig,
    WorkerRuntime,
    decode_envelope,
    encode_envelope,
    new_envelope,
)
from flowforge.expressions import evaluate, render_template
from flowforge.mapping import MappingEngine, is_valid, validate
from flowforge.outbox import (
    ConsumerDedupe,
    InMemoryOutboxStore,
    InMemoryPublisher,
    OutboxDispatcher,
    OutboxDispatcherConfig,
    OutboxState,
)
from flowforge.query import QueryEngine
from flowforge.slo import (
    AlertEvaluator,
    AlertRule,
    AlertSeverity,
    AlertState,
    BucketSeries,
    SloDefinition,
    SloStatus,
    burn_rate,
    build_slo_report,
)
from flowforge.templates import (
    TemplateParameter,
    TemplateRegistry,
    WorkflowTemplate,
    instantiate,
)

UTC = timezone.utc
NEW_YORK = ZoneInfo("America/New_York")
T0 = datetime(2026, 1, 5, 9, 0, tzinfo=UTC)
QUERY_SECRET = "flowforge-v07-e2e-secret-0123456789"

RESULT_SCHEMA = {
    "id": "str",
    "run_id": "str",
    "status": {
        "type": "enum",
        "values": ["succeeded", "failed", "cancelled", "timed_out"],
    },
    "amount": "float",
    "attempt": "int",
    "priority": "int",
    "worker": "str",
}

MAPPED_ORDER_SCHEMA = {
    "type": "object",
    "required": ["order_id", "region", "amount", "items"],
    "additionalProperties": False,
    "properties": {
        "order_id": {"type": "string", "minLength": 1},
        "region": {"type": "string", "enum": ["us", "eu"]},
        "amount": {"type": "integer", "minimum": 1},
        "priority": {"type": "string"},
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["sku", "qty"],
                "additionalProperties": False,
                "properties": {
                    "sku": {"type": "string", "minLength": 1},
                    "qty": {"type": "integer", "minimum": 1},
                },
            },
        },
    },
}

QUERY_MESSAGES_SCHEMA = {
    "id": "str",
    "event_type": "str",
    "state": {
        "type": "enum",
        "values": ["pending", "claimed", "delivered", "dead"],
    },
    "attempts": "int",
    "partition": "str",
    "delivered": "int",
    "failed": "int",
}


class FakeClock:
    """Deterministic wall, monotonic, callable, and now() clock."""

    def __init__(self, value: datetime = T0) -> None:
        self.current = value
        self._monotonic = 0.0

    def __call__(self) -> datetime:
        return self.current

    def now(self) -> datetime:
        return self.current

    def monotonic(self) -> float:
        return self._monotonic

    def advance(self, seconds: float) -> None:
        self.current += timedelta(seconds=seconds)
        self._monotonic += seconds


def standard_calendar(
    *,
    timezone_name: str = "UTC",
    ranges: tuple[TimeRange, ...] | None = None,
    holidays: set[date] | None = None,
) -> BusinessCalendar:
    daily = ranges or (TimeRange(time(9), time(17)),)
    weekday_hours = [daily for _ in range(5)] + [() for _ in range(2)]
    return BusinessCalendar(
        "standard",
        timezone_name,
        weekday_hours=weekday_hours,
        holidays=holidays or set(),
    )


def order_template(version: str = "1.0.0", threshold: int = 1) -> WorkflowTemplate:
    return WorkflowTemplate(
        template_id="orders",
        name="Order Fulfilment",
        version=version,
        description="Create an order approval and execution workflow",
        tags=["orders", "approvals"],
        parameters=[
            TemplateParameter(
                "region",
                "string",
                validation={"pattern": r"^[a-z]+$"},
            ),
            TemplateParameter("threshold", "int", default=threshold, validation={"min": 1}),
            TemplateParameter(
                "deadline_hours",
                "int",
                required=False,
                default=2,
                validation={"min": 1, "max": 24},
            ),
        ],
        definition={
            "workflow_id": "orders-{{param.region}}",
            "region": "{{param.region}}",
            "threshold": "{{param.threshold}}",
            "deadline_hours": "{{param.deadline_hours}}",
            "expression": "amount >= threshold and region == expected_region",
        },
    )


def normalize_order_spec() -> list[dict[str, Any]]:
    return [
        {"target_path": "order_id", "source_path": "$.order_id", "transform": "trim"},
        {"target_path": "region", "source_path": "$.customer.region", "transform": "lower"},
        {"target_path": "customer", "source_path": "$.customer.name", "transform": "trim"},
        {"target_path": "amount", "source_path": "$.amount", "transform": "to_int"},
    ]


def create_approval(
    service: ApprovalService,
    *,
    request_id: str,
    approvers: tuple[str, ...] = ("bob",),
    tenant_id: str = "tenant-a",
    workflow_id: str = "orders-us",
    policy: ApprovalPolicy | None = None,
    payload: dict[str, Any] | None = None,
    expires_in: timedelta = timedelta(hours=2),
    idempotency_key: str | None = None,
    title: str = "Approve order",
) -> Any:
    return service.create(
        request_id=request_id,
        run_id=f"run-{request_id}",
        workflow_id=workflow_id,
        node_id="approval",
        tenant_id=tenant_id,
        title=title,
        requester="requester",
        approver_users=approvers,
        policy=ApprovalPolicy.any_one() if policy is None else policy,
        payload_summary=payload or {"order_id": request_id},
        expires_at=service.current_time() + expires_in,
        idempotency_key=idempotency_key,
    )


def make_worker(
    source: InMemoryTaskSource,
    clock: FakeClock,
    handlers: dict[str, Any],
    *,
    max_tasks_per_poll: int = 1,
    concurrency: int = 1,
    result_store: InMemoryResultStore | None = None,
) -> tuple[WorkerRuntime, InMemoryResultStore]:
    store = result_store or InMemoryResultStore(clock=clock)
    worker = WorkerRuntime(
        WorkerConfig(
            worker_id="worker-v07",
            concurrency=concurrency,
            max_tasks_per_poll=max_tasks_per_poll,
            base_backoff=0.0,
            backoff_multiplier=1.0,
            max_backoff=0.0,
            backoff_jitter=0.0,
            backoff_seed=1,
        ),
        task_source=source,
        result_store=store,
        handlers=handlers,
        clock=clock,
    )
    return worker, store


def result_records(results: list[TaskResult]) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for result in results:
        output = result.output if isinstance(result.output, dict) else {}
        records.append(
            {
                "id": result.task_id,
                "run_id": result.run_id,
                "status": result.status.value,
                "amount": float(output.get("amount", 0)),
                "attempt": result.attempt,
                "priority": int(output.get("priority", 0)),
                "worker": result.worker_id,
            }
        )
    return records


def outbox_config(**overrides: Any) -> OutboxDispatcherConfig:
    values: dict[str, Any] = {
        "batch_size": 100,
        "lease_seconds": 30.0,
        "max_attempts": 5,
        "backoff_base_seconds": 0.0,
        "backoff_max_seconds": 0.0,
        "ordered_partitions": False,
    }
    values.update(overrides)
    return OutboxDispatcherConfig(**values)


class V07IntegrationTests(unittest.TestCase):
    def test_full_order_pipeline_from_template_to_sla(self) -> None:
        clock = FakeClock()
        calendar = standard_calendar()
        registry = TemplateRegistry()
        published = registry.publish(order_template())
        instantiated = instantiate(
            published,
            {"region": "us", "threshold": 100, "deadline_hours": 2},
        )

        mapped, report = MappingEngine(normalize_order_spec()).apply(
            {
                "order_id": "  order-42  ",
                "amount": "250",
                "customer": {"name": "  Ada  ", "region": "US"},
            }
        )
        self.assertTrue(report.ok)
        self.assertTrue(
            evaluate(
                instantiated["expression"],
                {
                    **mapped,
                    "threshold": instantiated["threshold"],
                    "expected_region": instantiated["region"],
                },
            )
        )

        approvals = ApprovalService(clock=clock)
        request = create_approval(
            approvals,
            request_id="approval-42",
            workflow_id=instantiated["workflow_id"],
            payload=mapped,
        )
        approved = approvals.decide(request.request_id, "bob", Verdict.APPROVE)
        self.assertIs(approved.state, ApprovalState.APPROVED)

        deadline = calendar.add_business_time(
            T0,
            timedelta(hours=instantiated["deadline_hours"]),
        )
        envelope = new_envelope(
            task_id="task-42",
            workflow_id=instantiated["workflow_id"],
            run_id=request.run_id,
            node_id="execute-order",
            payload={"mapped": mapped, "approval_id": approved.request_id},
            created_at=T0,
            deadline=deadline,
        )
        source = InMemoryTaskSource(clock=clock)
        source.enqueue(envelope)

        def execute_order(task: Any, token: Any) -> dict[str, Any]:
            return {
                "order_id": task.payload["mapped"]["order_id"],
                "amount": task.payload["mapped"]["amount"],
                "approval_id": task.payload["approval_id"],
            }

        worker, result_store = make_worker(source, clock, {"execute-order": execute_order})
        self.assertEqual(worker.run_once(), 1)
        result = result_store.list(request.run_id)[0]
        self.assertIs(result.status, TaskStatus.SUCCEEDED)

        outbox = InMemoryOutboxStore(clock=clock)
        completion = outbox.append(
            aggregate_type="run",
            aggregate_id=request.run_id,
            event_type="run.completed",
            payload={**result.output, "task_id": result.task_id},
            created_at=T0,
            idempotency_key=f"completed:{result.task_id}",
        )
        publisher = InMemoryPublisher()
        dispatch = OutboxDispatcher(outbox, publisher, config=outbox_config(), clock=clock)
        self.assertEqual(dispatch.run_once().delivered, 1)
        dedupe = ConsumerDedupe(clock=clock)
        dedupe_key = ConsumerDedupe.key_for(completion)
        self.assertTrue(dedupe.check_and_mark(dedupe_key))
        self.assertFalse(dedupe.check_and_mark(dedupe_key))

        records = [
            {
                "id": result.task_id,
                "run_id": result.run_id,
                "status": result.status.value,
                "amount": result.output["amount"],
                "approval_id": result.output["approval_id"],
            }
        ]
        engine = QueryEngine(
            {
                "id": "str",
                "run_id": "str",
                "status": {
                    "type": "enum",
                    "values": ["succeeded", "failed", "cancelled", "timed_out"],
                },
                "amount": "int",
                "approval_id": "str",
            },
            secret=QUERY_SECRET,
            clock=clock,
        )
        page = engine.apply(
            records,
            filter_str="status:eq:succeeded,amount:gte:100",
            sort_str="-amount",
            pagination="cursor",
            page_size=2,
        )
        self.assertEqual([item["id"] for item in page.items], ["task-42"])

        slo = SloDefinition("orders-success", 0.99, timedelta(hours=1))
        series = BucketSeries("1m", clock=clock)
        series.record(T0, good=1)
        self.assertEqual(
            burn_rate(slo, series, window=timedelta(minutes=5), now=T0 + timedelta(minutes=1)),
            0.0,
        )

        policy = SlaPolicy("order-sla", timedelta(hours=1), timedelta(hours=2))
        tracker = SlaTracker("order-42", policy, calendar).start(T0)
        tracker.record_response(T0 + timedelta(hours=1))
        tracker.resolve(T0 + timedelta(hours=2))
        self.assertIs(tracker.status(), SlaStatus.MET)

    def test_registry_versions_drive_schema_validated_mapping(self) -> None:
        registry = TemplateRegistry()
        registry.publish(order_template("1.0.0", threshold=100))
        registry.publish(order_template("2.0.0", threshold=300))
        latest = registry.get_latest_stable("orders")
        self.assertEqual(latest.version, "2.0.0")
        instantiated = instantiate(
            latest,
            {"region": "eu", "threshold": 200, "deadline_hours": 3},
        )

        mapping = MappingEngine(
            {
                "rules": [
                    {"target_path": "order_id", "source_path": "$.order_id", "transform": "trim"},
                    {"target_path": "region", "source_path": "$.region", "transform": "lower"},
                    {"target_path": "amount", "source_path": "$.amount", "transform": "to_int"},
                    {"target_path": "priority", "source_path": "$.priority", "default": "normal"},
                    {
                        "target_path": "items",
                        "source_path": "$.items",
                        "array": {
                            "rules": [
                                {"target_path": "sku", "source_path": "$.sku", "transform": "upper"},
                                {"target_path": "qty", "source_path": "$.qty", "transform": "to_int"},
                            ]
                        },
                    },
                ]
            }
        )
        mapped, report = mapping.apply(
            {
                "order_id": "  O-7 ",
                "region": "EU",
                "amount": "420",
                "items": [{"sku": "ab-1", "qty": "2"}, {"sku": "cd-2", "qty": 3}],
            }
        )
        self.assertTrue(report.ok)
        self.assertTrue(is_valid(mapped, MAPPED_ORDER_SCHEMA))
        self.assertEqual(mapped["items"][0], {"sku": "AB-1", "qty": 2})
        self.assertTrue(
            evaluate(
                "amount * len(items) >= threshold and region == expected_region",
                {
                    **mapped,
                    "threshold": instantiated["threshold"],
                    "expected_region": instantiated["region"],
                },
            )
        )
        self.assertEqual(validate({"amount": "bad"}, MAPPED_ORDER_SCHEMA)[0].code, "required")

    def test_secret_template_parameter_stays_redacted_in_execution_payload(self) -> None:
        template = WorkflowTemplate(
            template_id="secret-orders",
            name="Secret Order Template",
            version="1.0.0",
            parameters=[
                TemplateParameter("api_key", "string", secret=True),
                TemplateParameter("region", "string"),
            ],
            definition={
                "credential": "{{param.api_key}}",
                "region": "{{param.region}}",
            },
        )
        result = instantiate(
            template,
            {"api_key": "sk-live-never-leak", "region": "us"},
        )
        mapped, report = MappingEngine(
            [
                {"target_path": "credential", "source_path": "$.credential"},
                {"target_path": "region", "source_path": "$.region"},
            ]
        ).apply(result.definition)
        self.assertTrue(report.ok)
        self.assertTrue(
            evaluate("contains(credential, 'credential:')", mapped)
        )
        envelope = new_envelope(
            task_id="secret-task",
            workflow_id="secret-orders",
            run_id="secret-run",
            node_id="call-api",
            payload=mapped,
            created_at=T0,
        )
        encoded = encode_envelope(envelope)
        self.assertNotIn("sk-live-never-leak", encoded)
        self.assertIn("credential:", encoded)

    def test_mapping_conditions_and_expression_gate_approval(self) -> None:
        clock = FakeClock()
        engine = MappingEngine(
            [
                {"target_path": "order_id", "source_path": "$.order_id"},
                {"target_path": "amount", "source_path": "$.amount", "transform": "to_int"},
                {"target_path": "risk_score", "source_path": "$.risk", "transform": "to_int"},
                {"target_path": "is_test", "source_path": "$.is_test", "default": False, "transform": "to_bool"},
                {
                    "target_path": "vip",
                    "constant": True,
                    "condition": {"path": "$.tier", "equals": "gold"},
                },
            ]
        )
        high_risk, report = engine.apply(
            {"order_id": "o-1", "amount": "650", "risk": "72", "tier": "gold"}
        )
        self.assertTrue(report.ok)
        self.assertTrue(high_risk["vip"])
        should_approve = evaluate(
            "(risk_score >= 70 or amount > 500) and not is_test",
            {**high_risk, "vip": high_risk.get("vip", False)},
        )
        self.assertTrue(should_approve)

        service = ApprovalService(clock=clock)
        if should_approve:
            request = create_approval(
                service,
                request_id="gate-1",
                payload=high_risk,
                title="High-risk order",
            )
            self.assertIs(request.state, ApprovalState.PENDING)

        low_risk, _ = engine.apply(
            {"order_id": "o-2", "amount": "100", "risk": "10", "is_test": "false"}
        )
        self.assertFalse(
            evaluate(
                "(risk_score >= 70 or amount > 500) and not is_test",
                {**low_risk, "vip": low_risk.get("vip", False)},
            )
        )

    def test_expression_rendering_builds_approval_and_query_record(self) -> None:
        clock = FakeClock()
        mapped, _ = MappingEngine(normalize_order_spec()).apply(
            {
                "order_id": "order-9",
                "amount": "900",
                "customer": {"name": "Grace", "region": "us"},
            }
        )
        title = render_template("Approve {{ order_id }} for {{ customer }}", mapped)
        self.assertEqual(title, "Approve order-9 for Grace")

        service = ApprovalService(clock=clock)
        request = create_approval(
            service,
            request_id="render-1",
            payload={"order_id": mapped["order_id"], "amount": mapped["amount"], "api_key": "secret"},
            title=title,
        )
        self.assertEqual(request.title, title)
        self.assertEqual(request.payload_summary["api_key"], REDACTED_VALUE)
        service.decide(request.request_id, "bob", Verdict.APPROVE)

        records = [
            {
                "id": item.request_id,
                "state": item.state.value,
                "title": item.title,
                "tenant": item.tenant_id or "",
            }
            for item in service.list()
        ]
        engine = QueryEngine(
            {
                "id": "str",
                "state": {
                    "type": "enum",
                    "values": ["pending", "approved", "rejected", "expired", "cancelled", "escalated"],
                },
                "title": "str",
                "tenant": "str",
            },
            secret=QUERY_SECRET,
            clock=clock,
        )
        page = engine.apply(records, filter_str="state:eq:approved", sort_str="+title")
        self.assertEqual([item["title"] for item in page.items], [title])

    def test_quorum_approval_gates_execution_envelope(self) -> None:
        clock = FakeClock()
        calendar = standard_calendar()
        service = ApprovalService(clock=clock)
        request = create_approval(
            service,
            request_id="quorum-1",
            approvers=("bob", "carol", "dave"),
            policy=ApprovalPolicy.of_quorum(2),
        )
        first = service.decide(request.request_id, "bob", Verdict.APPROVE)
        self.assertIs(first.state, ApprovalState.PENDING)
        envelopes: list[Any] = []
        if first.state is ApprovalState.APPROVED:
            envelopes.append("unexpected")
        second = service.decide(request.request_id, "carol", Verdict.APPROVE)
        self.assertIs(second.state, ApprovalState.APPROVED)
        self.assertEqual(second.version, 3)

        deadline = calendar.add_business_time(T0, timedelta(hours=3))
        envelope = new_envelope(
            task_id="quorum-task",
            workflow_id=request.workflow_id,
            run_id=request.run_id,
            node_id="execute",
            payload={"approval_id": second.request_id},
            created_at=T0,
            deadline=deadline,
        )
        self.assertEqual(envelope.deadline, T0 + timedelta(hours=3))
        self.assertEqual(envelopes, [])

    def test_rejected_approval_emits_outbox_event_without_execution(self) -> None:
        clock = FakeClock()
        service = ApprovalService(clock=clock)
        request = create_approval(service, request_id="reject-1")
        rejected = service.decide(
            request.request_id,
            "bob",
            Verdict.REJECT,
            comment="missing budget",
        )
        self.assertIs(rejected.state, ApprovalState.REJECTED)

        store = InMemoryOutboxStore(clock=clock)
        message = store.append(
            aggregate_type="approval",
            aggregate_id=rejected.request_id,
            event_type="approval.rejected",
            payload={"request_id": rejected.request_id, "state": rejected.state.value},
            created_at=T0,
            idempotency_key=f"approval:{rejected.request_id}:rejected",
        )
        publisher = InMemoryPublisher()
        dispatcher = OutboxDispatcher(store, publisher, config=outbox_config(), clock=clock)
        self.assertEqual(dispatcher.run_once().delivered, 1)
        self.assertEqual(publisher.published[0].message_id, message.message_id)

        records = [
            {
                "id": message.message_id,
                "event_type": message.event_type,
                "state": store.get(message.message_id).state.value,
                "attempts": store.get(message.message_id).attempts,
                "partition": "",
                "delivered": 1,
                "failed": 0,
            }
        ]
        engine = QueryEngine(QUERY_MESSAGES_SCHEMA, secret=QUERY_SECRET, clock=clock)
        page = engine.apply(records, filter_str="event_type:eq:approval.rejected")
        self.assertEqual(page.total, 1)

    def test_approval_expiry_reports_through_query_and_slo(self) -> None:
        clock = FakeClock()
        service = ApprovalService(clock=clock)
        create_approval(
            service,
            request_id="expire-1",
            expires_in=timedelta(minutes=30),
        )
        create_approval(service, request_id="ok-1", expires_in=timedelta(hours=2))
        service.decide("ok-1", "bob", Verdict.APPROVE)
        clock.advance(30 * 60)
        expired = service.expire_due()
        self.assertEqual([item.request_id for item in expired], ["expire-1"])
        self.assertIs(expired[0].state, ApprovalState.EXPIRED)

        records = [
            {"id": item.request_id, "state": item.state.value, "tenant": item.tenant_id or ""}
            for item in service.list()
        ]
        engine = QueryEngine(
            {
                "id": "str",
                "state": {
                    "type": "enum",
                    "values": ["pending", "approved", "rejected", "expired", "cancelled", "escalated"],
                },
                "tenant": "str",
            },
            secret=QUERY_SECRET,
            clock=clock,
        )
        page = engine.apply(records, filter_str="state:eq:expired")
        self.assertEqual([item["id"] for item in page.items], ["expire-1"])

        slo = SloDefinition("approval-success", 0.75, timedelta(hours=1))
        series = BucketSeries("1m", clock=clock)
        series.record(clock.current, good=1, bad=1)
        self.assertAlmostEqual(
            burn_rate(slo, series, window=timedelta(minutes=5), now=clock.current + timedelta(minutes=1)),
            2.0,
        )

    def test_approval_pagination_and_stats_feed_query_engine(self) -> None:
        clock = FakeClock()
        service = ApprovalService(clock=clock)
        for index in range(3):
            create_approval(service, request_id=f"a-{index}", tenant_id="tenant-a")
        for index in range(2):
            create_approval(service, request_id=f"b-{index}", tenant_id="tenant-b")
        service.decide("a-0", "bob", Verdict.APPROVE)
        service.decide("a-1", "bob", Verdict.REJECT)

        page = service.list_page(tenant_id="tenant-a", page=1, page_size=2)
        self.assertEqual(page.total, 3)
        self.assertEqual(len(page.items), 2)
        self.assertTrue(page.has_more)
        self.assertEqual(page.next_offset, 2)

        stats = service.stats()
        self.assertEqual(stats.total, 5)
        self.assertEqual(stats.counts_by_state[ApprovalState.PENDING], 3)
        self.assertEqual(stats.counts_by_state[ApprovalState.APPROVED], 1)
        self.assertEqual(stats.counts_by_state[ApprovalState.REJECTED], 1)

        records = [
            {
                "id": item.request_id,
                "state": item.state.value,
                "tenant": item.tenant_id or "",
                "priority": index,
            }
            for index, item in enumerate(service.list())
        ]
        engine = QueryEngine(
            {
                "id": "str",
                "state": {
                    "type": "enum",
                    "values": ["pending", "approved", "rejected", "expired", "cancelled", "escalated"],
                },
                "tenant": "str",
                "priority": "int",
            },
            secret=QUERY_SECRET,
            clock=clock,
        )
        cursor_page = engine.apply(
            records,
            filter_str="state:eq:pending,tenant:eq:tenant-a",
            sort_str="-priority,+id",
            pagination="cursor",
            page_size=1,
        )
        self.assertEqual([item["id"] for item in cursor_page.items], ["a-2"])

    def test_approval_idempotency_and_outbox_consumer_dedupe(self) -> None:
        clock = FakeClock()
        service = ApprovalService(clock=clock)
        events: list[Any] = []
        service.add_audit_listener(events.append)
        first = create_approval(
            service,
            request_id="idem-1",
            idempotency_key="approval-create-idem",
        )
        replay = create_approval(
            service,
            request_id="idem-1",
            idempotency_key="approval-create-idem",
        )
        self.assertEqual(replay.request_id, first.request_id)
        self.assertEqual([event.event_type for event in events], [AuditEventType.CREATED])
        service.decide(first.request_id, "bob", Verdict.APPROVE)
        self.assertEqual(events[-1].event_type, AuditEventType.DECIDED)

        store = InMemoryOutboxStore(clock=clock)
        kwargs = {
            "aggregate_type": "approval",
            "aggregate_id": first.request_id,
            "event_type": "approval.approved",
            "payload": {"request_id": first.request_id, "actor": "bob"},
            "created_at": T0,
            "idempotency_key": f"approval:{first.request_id}:approved",
        }
        message = store.append(**kwargs)
        duplicate = store.append(**kwargs)
        self.assertEqual(message.message_id, duplicate.message_id)
        self.assertEqual(len(store), 1)

        publisher = InMemoryPublisher()
        dispatcher = OutboxDispatcher(store, publisher, config=outbox_config(), clock=clock)
        self.assertEqual(dispatcher.run_once().delivered, 1)
        dedupe = ConsumerDedupe(clock=clock)
        key = ConsumerDedupe.key_for(message)
        self.assertTrue(dedupe.check_and_mark(key))
        self.assertFalse(dedupe.check_and_mark(key))

    def test_execution_envelope_roundtrip_through_outbox_completion(self) -> None:
        clock = FakeClock()
        template = instantiate(
            order_template(),
            {"region": "us", "threshold": 50},
        )
        mapped, _ = MappingEngine(normalize_order_spec()).apply(
            {"order_id": "rt-1", "amount": "125", "customer": {"name": "Lin", "region": "US"}}
        )
        self.assertTrue(
            evaluate(
                template["expression"],
                {**mapped, "threshold": template["threshold"], "expected_region": template["region"]},
            )
        )
        envelope = new_envelope(
            task_id="roundtrip-1",
            workflow_id=template["workflow_id"],
            run_id="run-roundtrip",
            node_id="execute-order",
            payload={"mapped": mapped, "threshold": template["threshold"]},
            created_at=T0,
        )
        serialized = encode_envelope(envelope)
        decoded = decode_envelope(serialized)
        self.assertEqual(decoded.task_id, envelope.task_id)
        self.assertEqual(decoded.payload["mapped"], mapped)

        store = InMemoryOutboxStore(clock=clock)
        store.append(
            aggregate_type="run",
            aggregate_id=decoded.run_id,
            event_type="run.completed",
            payload=dict(decoded.payload["mapped"]),
            created_at=T0,
            idempotency_key=f"complete:{decoded.task_id}",
        )
        publisher = InMemoryPublisher()
        dispatcher = OutboxDispatcher(store, publisher, config=outbox_config(), clock=clock)
        result = dispatcher.run_once()
        self.assertEqual(result.delivered, 1)
        self.assertEqual(publisher.published[0].payload["order_id"], "rt-1")
        delivered = store.get(publisher.published[0].message_id)
        self.assertIsNotNone(delivered)
        assert delivered is not None

        engine = QueryEngine(
            {"id": "str", "event_type": "str", "state": {"type": "enum", "values": ["pending", "claimed", "delivered", "dead"]}},
            secret=QUERY_SECRET,
            clock=clock,
        )
        page = engine.apply(
            [
                {
                    "id": publisher.published[0].message_id,
                    "event_type": publisher.published[0].event_type,
                    "state": delivered.state.value,
                }
            ],
            filter_str="state:eq:delivered",
        )
        self.assertEqual(page.total, 1)

    def test_worker_results_paginate_with_filtered_cursor(self) -> None:
        clock = FakeClock()
        source = InMemoryTaskSource(clock=clock)
        amounts = [50, 150, 250, 350, 450, 550, 650]
        for index, amount in enumerate(amounts):
            source.enqueue(
                new_envelope(
                    task_id=f"task-{index}",
                    workflow_id="orders-us",
                    run_id="run-results",
                    node_id="execute",
                    payload={"amount": amount},
                    created_at=T0,
                )
            )

        worker, result_store = make_worker(
            source,
            clock,
            {"execute": lambda task: {"amount": task.payload["amount"]}},
            max_tasks_per_poll=7,
            concurrency=4,
        )
        self.assertEqual(worker.run_once(), 4)
        self.assertEqual(worker.run_once(), 3)
        results = result_store.list("run-results")
        self.assertEqual(len(results), 7)

        records = result_records(results)
        schema = {**RESULT_SCHEMA, "approval_id": "str"}
        engine = QueryEngine(schema, secret=QUERY_SECRET, clock=clock, page_size=2)
        seen: list[str] = []
        page = engine.apply(
            records,
            filter_str="status:eq:succeeded,amount:gte:150",
            sort_str="-amount,+id",
            pagination="cursor",
            page_size=2,
        )
        while True:
            seen.extend(str(item["id"]) for item in page.items)
            if not page.has_next:
                break
            page = engine.apply(
                records,
                filter_str="status:eq:succeeded,amount:gte:150",
                sort_str="-amount,+id",
                page_size=2,
                cursor=page.next_cursor,
            )
        self.assertEqual(seen, [f"task-{index}" for index in (6, 5, 4, 3, 2, 1)])

        slo = SloDefinition("worker", 0.99, timedelta(hours=1))
        series = BucketSeries("1m", clock=clock)
        series.record(T0, good=len(results))
        self.assertEqual(
            series.good_sum(T0, T0 + timedelta(minutes=1)),
            float(len(results)),
        )
        self.assertEqual(
            burn_rate(slo, series, window=timedelta(minutes=5), now=T0 + timedelta(minutes=1)),
            0.0,
        )

    def test_worker_priority_uses_calendar_derived_deadlines(self) -> None:
        clock = FakeClock()
        calendar = standard_calendar()
        source = InMemoryTaskSource(clock=clock)
        specs = [
            ("low", Priority.LOW, 4),
            ("normal", Priority.NORMAL, 3),
            ("high", Priority.HIGH, 2),
            ("critical", Priority.CRITICAL, 1),
        ]
        for name, priority, hours in specs:
            source.enqueue(
                new_envelope(
                    task_id=name,
                    workflow_id="orders-us",
                    run_id="run-priority",
                    node_id="execute",
                    priority=priority,
                    payload={"priority": int(priority)},
                    created_at=T0,
                    deadline=calendar.add_business_time(T0, timedelta(hours=hours)),
                )
            )

        executed: list[str] = []

        def handler(task: Any) -> dict[str, Any]:
            executed.append(task.task_id)
            return {"priority": int(task.priority)}

        worker, result_store = make_worker(source, clock, {"execute": handler})
        for _ in range(4):
            worker.run_once()
        self.assertEqual(executed, ["critical", "high", "normal", "low"])

        records = result_records(result_store.list("run-priority"))
        engine = QueryEngine(RESULT_SCHEMA, secret=QUERY_SECRET, clock=clock)
        page = engine.apply(records, filter_str="status:eq:succeeded", sort_str="-priority,+id")
        self.assertEqual(
            [item["id"] for item in page.items],
            ["critical", "high", "normal", "low"],
        )

    def test_worker_retry_exhaustion_feeds_dlq_outbox_and_slo(self) -> None:
        clock = FakeClock()
        source = InMemoryTaskSource(clock=clock)
        source.enqueue(
            new_envelope(
                task_id="retry-task",
                workflow_id="orders-us",
                run_id="run-retry",
                node_id="flaky",
                payload={"amount": 10},
                created_at=T0,
                max_attempts=2,
            )
        )
        attempts = 0

        def flaky(task: Any) -> dict[str, Any]:
            nonlocal attempts
            attempts += 1
            raise RuntimeError("downstream unavailable")

        worker, result_store = make_worker(source, clock, {"flaky": flaky})
        self.assertEqual(worker.run_once(), 1)
        self.assertEqual(source.stats().retries_scheduled, 1)
        self.assertEqual(source.stats().ready, 1)
        worker.run_once()
        self.assertEqual(source.stats().dlq, 1)
        self.assertEqual(attempts, 2)

        results = result_store.list("run-retry")
        self.assertEqual(len(results), 1)
        self.assertIs(results[0].status, TaskStatus.FAILED)
        self.assertEqual(results[0].attempt, 2)

        outbox = InMemoryOutboxStore(clock=clock)
        outbox.append(
            aggregate_type="run",
            aggregate_id="run-retry",
            event_type="task.dead_lettered",
            payload={"task_id": results[0].task_id, "error": results[0].error_message or ""},
            created_at=clock.current,
            idempotency_key="dead:retry-task",
        )
        publisher = InMemoryPublisher()
        dispatcher = OutboxDispatcher(outbox, publisher, config=outbox_config(), clock=clock)
        self.assertEqual(dispatcher.run_once().delivered, 1)

        slo = SloDefinition("task-success", 0.999, timedelta(hours=1))
        series = BucketSeries("1m", clock=clock)
        series.record(clock.current, bad=1)
        self.assertGreater(
            burn_rate(slo, series, window=timedelta(minutes=5), now=clock.current + timedelta(minutes=1)),
            100.0,
        )

        engine = QueryEngine(RESULT_SCHEMA, secret=QUERY_SECRET, clock=clock)
        page = engine.apply(
            result_records(results),
            filter_str="status:eq:failed,attempt:eq:2",
        )
        self.assertEqual([item["id"] for item in page.items], ["retry-task"])

    def test_expired_calendar_deadline_times_out_task_and_records_slo(self) -> None:
        clock = FakeClock()
        calendar = standard_calendar()
        deadline = calendar.add_business_time(T0, timedelta(hours=1))
        envelope = new_envelope(
            task_id="expired-task",
            workflow_id="orders-us",
            run_id="run-expired",
            node_id="slow",
            payload={"amount": 1},
            created_at=T0,
            deadline=deadline,
        )
        clock.advance(2 * 60 * 60)
        source = InMemoryTaskSource(clock=clock)
        source.enqueue(envelope)
        calls: list[str] = []

        def slow(task: Any) -> dict[str, Any]:
            calls.append(task.task_id)
            return {"amount": 1}

        worker, result_store = make_worker(source, clock, {"slow": slow})
        worker.run_once()
        results = result_store.list("run-expired")
        self.assertEqual(calls, [])
        self.assertEqual(len(results), 1)
        self.assertIs(results[0].status, TaskStatus.TIMED_OUT)

        outbox = InMemoryOutboxStore(clock=clock)
        outbox.append(
            aggregate_type="run",
            aggregate_id="run-expired",
            event_type="task.timed_out",
            payload={"task_id": "expired-task"},
            created_at=clock.current,
            idempotency_key="timeout:expired-task",
        )
        publisher = InMemoryPublisher()
        OutboxDispatcher(outbox, publisher, config=outbox_config(), clock=clock).run_once()
        self.assertEqual(publisher.published[0].event_type, "task.timed_out")

        series = BucketSeries("1m", clock=clock)
        series.record(clock.current, bad=1)
        slo = SloDefinition("deadline", 0.95, timedelta(hours=1))
        self.assertGreater(
            burn_rate(slo, series, window=timedelta(minutes=5), now=clock.current + timedelta(minutes=1)),
            1.0,
        )
        engine = QueryEngine(RESULT_SCHEMA, secret=QUERY_SECRET, clock=clock)
        page = engine.apply(result_records(results), filter_str="status:eq:timed_out")
        self.assertEqual(page.total, 1)

    def test_fenced_result_store_and_query_reflect_latest_attempt(self) -> None:
        clock = FakeClock()
        approvals = ApprovalService(clock=clock)
        request = create_approval(approvals, request_id="fence-approval")
        approved = approvals.decide(request.request_id, "bob", Verdict.APPROVE)

        store = InMemoryResultStore(clock=clock)
        first = TaskResult(
            task_id="fenced-task",
            run_id="run-fence",
            status=TaskStatus.FAILED,
            output={"approval_id": approved.request_id, "attempt": 1},
            error_type="RuntimeError",
            error_message="transient",
            worker_id="worker-1",
            fencing_token=1,
            started_at=T0,
            finished_at=T0 + timedelta(seconds=1),
            attempt=1,
        )
        second = TaskResult(
            task_id="fenced-task",
            run_id="run-fence",
            status=TaskStatus.SUCCEEDED,
            output={"approval_id": approved.request_id, "attempt": 2},
            worker_id="worker-2",
            fencing_token=2,
            started_at=T0,
            finished_at=T0 + timedelta(seconds=2),
            attempt=2,
        )
        store.put(first)
        store.put(second)
        with self.assertRaises(StaleFencingTokenError):
            store.put(first)

        records = [
            {
                "id": item.task_id,
                "status": item.status.value,
                "attempt": item.attempt,
                "approval_id": item.output["approval_id"],
            }
            for item in store.list("run-fence")
        ]
        engine = QueryEngine(
            {
                "id": "str",
                "status": {"type": "enum", "values": ["succeeded", "failed", "cancelled", "timed_out"]},
                "attempt": "int",
                "approval_id": "str",
            },
            secret=QUERY_SECRET,
            clock=clock,
        )
        page = engine.apply(records, filter_str="approval_id:eq:fence-approval,status:eq:succeeded")
        self.assertEqual([(item["id"], item["attempt"]) for item in page.items], [("fenced-task", 2)])

    def test_outbox_retry_recovery_uses_consumer_dedupe_and_slo(self) -> None:
        clock = FakeClock()
        store = InMemoryOutboxStore(clock=clock)
        message = store.append(
            aggregate_type="run",
            aggregate_id="run-recover",
            event_type="run.completed",
            payload={"run_id": "run-recover"},
            created_at=T0,
            idempotency_key="recover:run",
        )
        publisher = InMemoryPublisher()
        publisher.fail_next(2)
        dispatcher = OutboxDispatcher(
            store,
            publisher,
            config=outbox_config(max_attempts=5),
            clock=clock,
        )
        outcomes = [dispatcher.run_once() for _ in range(3)]
        self.assertEqual([item.publish_failures for item in outcomes], [1, 1, 0])
        self.assertEqual(outcomes[-1].delivered, 1)
        self.assertEqual(publisher.attempts, 3)
        self.assertEqual(publisher.published[0].message_id, message.message_id)
        metrics = dispatcher.metrics()
        self.assertEqual(metrics.delivered, 1)
        self.assertEqual(metrics.publish_failures, 2)

        dedupe = ConsumerDedupe(clock=clock)
        key = ConsumerDedupe.key_for(message)
        self.assertTrue(dedupe.check_and_mark(key))
        self.assertFalse(dedupe.check_and_mark(key))

        series = BucketSeries("1m", clock=clock)
        for outcome in outcomes:
            series.record(
                clock.current,
                good=outcome.delivered,
                bad=outcome.publish_failures,
            )
        slo = SloDefinition("outbox-delivery", 0.5, timedelta(hours=1))
        self.assertGreater(
            burn_rate(slo, series, window=timedelta(minutes=5), now=clock.current + timedelta(minutes=1)),
            1.0,
        )

        dispatcher_records = [
            {
                "id": str(index),
                "event_type": "run.completed",
                "state": "pending",
                "attempts": 0,
                "partition": "",
                "delivered": outcome.delivered,
                "failed": outcome.publish_failures,
            }
            for index, outcome in enumerate(outcomes)
        ]
        engine = QueryEngine(QUERY_MESSAGES_SCHEMA, secret=QUERY_SECRET, clock=clock)
        page = engine.apply(dispatcher_records, filter_str="failed:eq:1", sort_str="+id")
        self.assertEqual([item["id"] for item in page.items], ["0", "1"])

    def test_outbox_dead_letter_requeue_is_visible_to_query(self) -> None:
        clock = FakeClock()
        store = InMemoryOutboxStore(clock=clock)
        message = store.append(
            aggregate_type="run",
            aggregate_id="run-dead",
            event_type="run.completed",
            payload={"run_id": "run-dead"},
            created_at=T0,
            max_attempts=1,
            idempotency_key="dead:run-dead",
        )
        publisher = InMemoryPublisher()
        publisher.fail_next(1)
        dispatcher = OutboxDispatcher(store, publisher, config=outbox_config(), clock=clock)
        first = dispatcher.run_once()
        self.assertEqual(first.dead_lettered, 1)
        dead = store.list_dead_letters()[0]
        self.assertIs(dead.state, OutboxState.DEAD)

        requeued = store.requeue(message.message_id)
        self.assertIs(requeued.state, OutboxState.PENDING)
        self.assertEqual(requeued.attempts, 0)
        second = dispatcher.run_once()
        self.assertEqual(second.delivered, 1)
        delivered = store.get(message.message_id)
        assert delivered is not None
        self.assertIs(delivered.state, OutboxState.DELIVERED)

        engine = QueryEngine(QUERY_MESSAGES_SCHEMA, secret=QUERY_SECRET, clock=clock)
        dead_page = engine.apply(
            [
                {
                    "id": dead.message_id,
                    "event_type": dead.event_type,
                    "state": dead.state.value,
                    "attempts": dead.attempts,
                    "partition": "",
                    "delivered": 0,
                    "failed": 1,
                }
            ],
            filter_str="state:eq:dead",
        )
        self.assertEqual(dead_page.total, 1)
        delivered_page = engine.apply(
            [
                {
                    "id": delivered.message_id,
                    "event_type": delivered.event_type,
                    "state": delivered.state.value,
                    "attempts": delivered.attempts,
                    "partition": "",
                    "delivered": 1,
                    "failed": 0,
                }
            ],
            filter_str="state:eq:delivered",
        )
        self.assertEqual(delivered_page.total, 1)

    def test_ordered_outbox_partitions_survive_query_pagination(self) -> None:
        clock = FakeClock()
        store = InMemoryOutboxStore(clock=clock, ordered_partitions=True)
        for message_id, partition in (
            ("p1-a", "p1"),
            ("p1-b", "p1"),
            ("p2-a", "p2"),
        ):
            store.append(
                message_id=message_id,
                aggregate_type="run",
                aggregate_id=partition,
                event_type="run.updated",
                payload={"id": message_id},
                created_at=T0,
                partition_key=partition,
            )
        publisher = InMemoryPublisher()
        dispatcher = OutboxDispatcher(
            store,
            publisher,
            config=outbox_config(batch_size=3, ordered_partitions=True),
            clock=clock,
        )
        dispatcher.run_once()
        self.assertEqual([item.message_id for item in publisher.published], ["p1-a", "p2-a"])
        dispatcher.run_once()
        self.assertEqual(
            [item.message_id for item in publisher.published],
            ["p1-a", "p2-a", "p1-b"],
        )

        records = [
            {
                "id": item.message_id,
                "event_type": item.event_type,
                "state": item.state.value,
                "attempts": item.attempts,
                "partition": item.partition_key or "",
                "delivered": 1,
                "failed": 0,
            }
            for item in publisher.published
        ]
        engine = QueryEngine(QUERY_MESSAGES_SCHEMA, secret=QUERY_SECRET, clock=clock)
        page = engine.apply(
            records,
            filter_str="partition:eq:p1",
            sort_str="+id",
            pagination="cursor",
            page_size=1,
        )
        self.assertEqual([item["id"] for item in page.items], ["p1-a"])
        second = engine.apply(
            records,
            filter_str="partition:eq:p1",
            sort_str="+id",
            page_size=1,
            cursor=page.next_cursor,
        )
        self.assertEqual([item["id"] for item in second.items], ["p1-b"])

    def test_query_offset_to_cursor_handoff_over_approval_records(self) -> None:
        clock = FakeClock()
        service = ApprovalService(clock=clock)
        for index in range(7):
            create_approval(service, request_id=f"req-{index}")
        records = [
            {
                "id": item.request_id,
                "state": item.state.value,
                "tenant": item.tenant_id or "",
            }
            for item in service.list()
        ]
        engine = QueryEngine(
            {
                "id": "str",
                "state": {
                    "type": "enum",
                    "values": ["pending", "approved", "rejected", "expired", "cancelled", "escalated"],
                },
                "tenant": "str",
            },
            secret=QUERY_SECRET,
            clock=clock,
            page_size=2,
        )
        offset = engine.apply(records, sort_str="+id")
        self.assertEqual(offset.page, 1)
        self.assertTrue(offset.has_next)
        self.assertIsNotNone(offset.next_cursor)

        cursor_page = engine.apply(records, sort_str="+id", cursor=offset.next_cursor)
        self.assertIsNone(cursor_page.page)
        self.assertEqual([item["id"] for item in cursor_page.items], ["req-2", "req-3"])

    def test_query_cursor_roundtrip_with_duplicate_sort_keys(self) -> None:
        clock = FakeClock()
        source = InMemoryTaskSource(clock=clock)
        ranks = [1, 1, 2, 2, 2, 3, 3]
        for index, rank in enumerate(ranks, start=1):
            source.enqueue(
                new_envelope(
                    task_id=f"task-{index:02d}",
                    workflow_id="orders-us",
                    run_id="run-ranks",
                    node_id="rank",
                    payload={"rank": rank},
                    created_at=T0,
                )
            )

        worker, store = make_worker(
            source,
            clock,
            {"rank": lambda task: {"rank": task.payload["rank"]}},
            max_tasks_per_poll=7,
            concurrency=4,
        )
        self.assertEqual(worker.run_once(), 4)
        self.assertEqual(worker.run_once(), 3)
        records = [
            {
                "id": result.task_id,
                "rank": result.output["rank"],
                "status": result.status.value,
            }
            for result in store.list("run-ranks")
        ]
        engine = QueryEngine(
            {
                "id": "str",
                "rank": "int",
                "status": {"type": "enum", "values": ["succeeded", "failed", "cancelled", "timed_out"]},
            },
            secret=QUERY_SECRET,
            clock=clock,
        )
        first = engine.apply(records, sort_str="+rank", pagination="cursor", page_size=2)
        second = engine.apply(
            records,
            sort_str="+rank",
            pagination="cursor",
            page_size=2,
            cursor=first.next_cursor,
        )
        back = engine.apply(
            records,
            sort_str="+rank",
            pagination="cursor",
            page_size=2,
            cursor=second.previous_cursor,
        )
        self.assertEqual([item["id"] for item in back.items], [item["id"] for item in first.items])

        seen: list[str] = []
        page = first
        while page.items:
            seen.extend(str(item["id"]) for item in page.items)
            if not page.has_next:
                break
            page = engine.apply(
                records,
                sort_str="+rank",
                pagination="cursor",
                page_size=2,
                cursor=page.next_cursor,
            )
        self.assertEqual(seen, [f"task-{index:02d}" for index in range(1, 8)])

    def test_slo_buckets_burn_rate_and_multiwindow_alert(self) -> None:
        clock = FakeClock(T0 + timedelta(minutes=5))
        template = WorkflowTemplate(
            template_id="slo-config",
            name="SLO Configuration",
            version="1.0.0",
            parameters=[
                TemplateParameter("target", "float", validation={"min": 0.5, "max": 0.9999}),
                TemplateParameter("alert_threshold", "float", validation={"min": 1.0}),
            ],
            definition={
                "target": "{{param.target}}",
                "alert_threshold": "{{param.alert_threshold}}",
            },
        )
        config = instantiate(template, {"target": 0.999, "alert_threshold": 8.0})
        counts, report = MappingEngine(
            [
                {"target_path": "good", "source_path": "$.good", "transform": "to_int"},
                {"target_path": "bad", "source_path": "$.bad", "transform": "to_int"},
            ]
        ).apply({"good": "9900", "bad": "100"})
        self.assertTrue(report.ok)

        series = BucketSeries("1m", clock=clock)
        for index in range(5):
            stamp = T0 + timedelta(minutes=index, seconds=30)
            series.record(stamp, good=counts["good"], bad=counts["bad"])
        slo = SloDefinition("api-availability", config["target"], timedelta(minutes=5))
        rate = burn_rate(slo, series, window=timedelta(minutes=5), now=clock.current)
        self.assertAlmostEqual(rate, 10.0)
        self.assertTrue(evaluate("burn_rate >= threshold", {"burn_rate": rate, "threshold": config["alert_threshold"]}))

        rule = AlertRule(
            name="page-fast",
            severity=AlertSeverity.PAGE,
            threshold=config["alert_threshold"],
            long_window=timedelta(minutes=5),
            short_window=timedelta(minutes=1),
            resolve_evaluations=2,
        )
        alerts = AlertEvaluator(slo, series, [rule], clock=clock).evaluate()
        self.assertEqual(len(alerts), 1)
        self.assertIs(alerts[0].state, AlertState.FIRING)
        self.assertIs(alerts[0].severity, AlertSeverity.PAGE)

    def test_slo_report_budget_and_markdown_from_outbox_outcomes(self) -> None:
        clock = FakeClock()
        store = InMemoryOutboxStore(clock=clock)
        store.append(
            message_id="msg-ok",
            aggregate_type="run",
            aggregate_id="run-ok",
            event_type="run.completed",
            payload={},
            created_at=T0,
        )
        store.append(
            message_id="msg-fail",
            aggregate_type="run",
            aggregate_id="run-fail",
            event_type="run.failed",
            payload={},
            created_at=T0,
            max_attempts=1,
        )
        publisher = InMemoryPublisher(fail_event_types=["run.failed"])
        dispatcher = OutboxDispatcher(store, publisher, config=outbox_config(), clock=clock)
        result = dispatcher.run_once()
        self.assertEqual(result.delivered, 1)
        self.assertEqual(result.dead_lettered, 1)

        messages = [store.get("msg-ok"), store.get("msg-fail")]
        good = sum(1 for message in messages if message and message.state is OutboxState.DELIVERED)
        bad = sum(1 for message in messages if message and message.state is OutboxState.DEAD)
        series = BucketSeries("1m", clock=clock)
        series.record(clock.current, good=good, bad=bad)
        slo = SloDefinition("workflow-delivery", 0.75, timedelta(hours=1))
        budget = slo.error_budget(good, bad)
        self.assertTrue(budget.exhausted)

        report = build_slo_report([(slo, series)], now=clock.current + timedelta(minutes=1))
        self.assertEqual(len(report), 1)
        self.assertIs(report.entries[0].status, SloStatus.BREACHED)
        payload = report.to_dict()
        self.assertEqual(payload["format"], "flowforge.slo.report")
        self.assertIn("workflow-delivery", report.to_markdown())
        self.assertEqual(json.loads(report.to_json())["slos"][0]["name"], "workflow-delivery")

    def test_slo_report_entries_are_queryable_and_filterable(self) -> None:
        end = T0 + timedelta(hours=2)
        clock = FakeClock(end)
        healthy = BucketSeries("1m", clock=clock)
        healthy.record(T0 + timedelta(hours=1, minutes=30), good=1000, bad=0)
        marginal = BucketSeries("1m", clock=clock)
        marginal.record(T0 + timedelta(hours=1, minutes=30), good=990, bad=10)
        failing = BucketSeries("1m", clock=clock)
        failing.record(T0 + timedelta(hours=1, minutes=30), good=800, bad=200)
        report = build_slo_report(
            [
                (SloDefinition("healthy", 0.99, timedelta(hours=1)), healthy),
                (SloDefinition("marginal", 0.999, timedelta(hours=1)), marginal),
                (SloDefinition("failing", 0.99, timedelta(hours=1)), failing),
            ],
            now=end,
        )
        records = [
            {
                "id": entry.name,
                "name": entry.name,
                "status": entry.status.value,
                "compliant": entry.compliant,
                "bad": entry.bad,
            }
            for entry in report.entries
        ]
        engine = QueryEngine(
            {
                "id": "str",
                "name": "str",
                "status": {"type": "enum", "values": ["HEALTHY", "AT_RISK", "BREACHED"]},
                "compliant": "bool",
                "bad": "float",
            },
            secret=QUERY_SECRET,
            clock=clock,
        )
        page = engine.apply(
            records,
            filter_str="compliant:eq:false",
            sort_str="-bad,+name",
        )
        self.assertEqual([item["name"] for item in page.items], ["failing", "marginal"])

    def test_business_calendar_pause_resume_controls_approval_sla_deadline(self) -> None:
        clock = FakeClock(datetime(2026, 1, 5, 16, 0, tzinfo=UTC))
        calendar = standard_calendar()
        policy = SlaPolicy("approval-sla", timedelta(hours=1), timedelta(hours=2))
        tracker = SlaTracker("ticket-1", policy, calendar).start(clock.current)
        tracker.transition("WAITING_APPROVAL", clock.current, reason="human approval")
        self.assertTrue(tracker.is_paused)

        approvals = ApprovalService(clock=clock)
        request = create_approval(
            approvals,
            request_id="calendar-approval",
            expires_in=timedelta(hours=24),
        )
        clock.current = datetime(2026, 1, 6, 10, 0, tzinfo=UTC)
        approved = approvals.decide(request.request_id, "bob", Verdict.APPROVE)
        tracker.resume(clock.current, state="IN_PROGRESS")
        tracker.record_response(clock.current)
        deadline = calendar.add_business_time(clock.current, timedelta(hours=2))
        envelope = new_envelope(
            task_id="calendar-task",
            workflow_id=request.workflow_id,
            run_id=request.run_id,
            node_id="execute",
            payload={"approval_id": approved.request_id},
            created_at=clock.current,
            deadline=deadline,
        )
        tracker.resolve(deadline)
        self.assertEqual(envelope.deadline, datetime(2026, 1, 6, 12, 0, tzinfo=UTC))
        self.assertIs(tracker.status(), SlaStatus.MET)
        self.assertEqual(tracker.elapsed_business_time(), timedelta(hours=2))

    def test_sla_due_events_publish_idempotently_through_outbox(self) -> None:
        clock = FakeClock()
        calendar = standard_calendar()
        service = SlaService(calendar, clock=clock)
        policy = SlaPolicy("support-sla", timedelta(hours=1), timedelta(hours=2))
        service.start_ticket("T-1", policy)
        events = service.scan_due(T0 + timedelta(hours=2))
        self.assertGreaterEqual(len(events), 4)
        self.assertTrue(any(event.event_type is SlaEventType.BREACH for event in events))
        self.assertEqual(service.scan_due(T0 + timedelta(hours=2, minutes=30)), ())

        store = InMemoryOutboxStore(clock=clock)
        for index, event in enumerate(events):
            store.append(
                message_id=f"sla-{index}",
                aggregate_type="sla",
                aggregate_id=event.ticket_id,
                event_type=f"sla.{event.event_type.value.lower()}",
                payload={
                    "ticket_id": event.ticket_id,
                    "target": event.target.value,
                    "due_at": event.due_at.isoformat(),
                    "threshold": event.threshold,
                },
                created_at=T0,
                idempotency_key=f"{event.ticket_id}:{event.event_type.value}:{event.target.value}:{event.threshold}",
            )
        publisher = InMemoryPublisher()
        dispatcher = OutboxDispatcher(store, publisher, config=outbox_config(), clock=clock)
        self.assertEqual(dispatcher.run_once().delivered, len(events))
        self.assertEqual(dispatcher.run_once().delivered, 0)

        dedupe = ConsumerDedupe(clock=clock)
        first_message = publisher.published[0]
        key = ConsumerDedupe.key_for(first_message)
        self.assertTrue(dedupe.check_and_mark(key))
        self.assertFalse(dedupe.check_and_mark(key))

        records = [
            {
                "id": message.message_id,
                "event_type": message.event_type,
                "state": message.state.value,
                "attempts": message.attempts,
                "partition": "",
                "delivered": 1,
                "failed": 0,
            }
            for message in publisher.published
        ]
        engine = QueryEngine(QUERY_MESSAGES_SCHEMA, secret=QUERY_SECRET, clock=clock)
        page = engine.apply(
            records,
            filter_str="event_type:eq:sla.breach",
            sort_str="+id",
            pagination="cursor",
            page_size=2,
        )
        self.assertGreaterEqual(page.total, 1)

    def test_holiday_and_dst_shift_sla_breach_prediction_and_envelope_deadline(self) -> None:
        holiday = date(2026, 3, 9)
        calendar = standard_calendar(
            timezone_name="America/New_York",
            holidays={holiday},
        )
        start = datetime(2026, 3, 6, 15, 0, tzinfo=NEW_YORK)
        expected = datetime(2026, 3, 10, 11, 0, tzinfo=NEW_YORK)
        policy = SlaPolicy("dst-sla", timedelta(hours=1), timedelta(hours=4))
        tracker = SlaTracker("dst-ticket", policy, calendar).start(start)
        predicted = tracker.breach_prediction(start)
        self.assertEqual(predicted, expected)
        self.assertEqual(calendar.business_time_between(start, predicted), timedelta(hours=4))
        self.assertEqual(calendar.add_business_time(start, timedelta(hours=4)), expected)

        envelope = new_envelope(
            task_id="dst-task",
            workflow_id="orders-ny",
            run_id="run-dst",
            node_id="execute",
            created_at=start.astimezone(UTC),
            deadline=predicted.astimezone(UTC),
        )
        self.assertEqual(envelope.deadline, datetime(2026, 3, 10, 15, 0, tzinfo=UTC))
        self.assertGreater(envelope.deadline, envelope.created_at)

    def test_calendar_registry_merged_shift_feeds_sla_service_stats(self) -> None:
        clock = FakeClock(datetime(2026, 1, 5, 10, 0, tzinfo=UTC))
        registry = CalendarRegistry()
        left = BusinessCalendar(
            "morning",
            "UTC",
            weekday_hours=[(TimeRange(time(9), time(12)),)] * 5 + [()] * 2,
        )
        right = BusinessCalendar(
            "afternoon",
            "UTC",
            weekday_hours=[(TimeRange(time(13), time(17)),)] * 5 + [()] * 2,
        )
        registry.register(left)
        registry.register(right)
        merged = registry.merge("morning", "afternoon", name="support")
        self.assertEqual(registry.names(), ("afternoon", "morning", "support"))
        self.assertFalse(merged.is_business_time(datetime(2026, 1, 5, 12, 30, tzinfo=UTC)))
        self.assertTrue(merged.is_business_time(datetime(2026, 1, 5, 14, 0, tzinfo=UTC)))

        approvals = ApprovalService(clock=clock)
        approval = create_approval(
            approvals,
            request_id="shift-approval",
            expires_in=timedelta(hours=12),
        )
        clock.current = datetime(2026, 1, 5, 11, 0, tzinfo=UTC)
        approved = approvals.decide(approval.request_id, "bob", Verdict.APPROVE)

        sla = SlaService(merged, clock=clock)
        policy = SlaPolicy("support-sla", timedelta(hours=2), timedelta(hours=4))
        sla.start_ticket("T-1", policy, now=datetime(2026, 1, 5, 10, 0, tzinfo=UTC))
        sla.start_ticket("T-2", policy, now=datetime(2026, 1, 5, 10, 0, tzinfo=UTC))
        sla.record_response("T-1", approved.decisions[0].decided_at)
        sla.resolve("T-1", datetime(2026, 1, 5, 14, 0, tzinfo=UTC))
        stats = sla.stats(now=datetime(2026, 1, 5, 17, 0, tzinfo=UTC))
        self.assertEqual(stats.total, 2)
        self.assertEqual(stats.resolved, 1)
        self.assertEqual(stats.met, 1)
        self.assertEqual(stats.breached, 1)
        self.assertAlmostEqual(stats.breach_rate, 0.5)
        self.assertEqual(stats.median_resolution_business_time, timedelta(hours=2))


if __name__ == "__main__":
    unittest.main()
