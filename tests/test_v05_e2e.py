"""End-to-end tests for the v0.5 dashboard and platform integration."""

from __future__ import annotations

import hashlib
import io
import json
import tempfile
import unittest
import zipfile
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from flowforge import (
    API_KEY_HEADER,
    AUDIT_ACTION,
    DASHBOARD_PATH,
    DASHBOARD_SCRIPT_PATH,
    IDEMPOTENCY_KEY_HEADER,
    IDEMPOTENCY_REPLAYED_HEADER,
    ApiKeyHasher,
    AuditOutcome,
    AuditService,
    BackupIntegrityError,
    BackupRestoreConflictError,
    BackupService,
    CheckpointPhase,
    CheckpointedWorkflowRunner,
    ConflictPolicy,
    CredentialResolutionError,
    CredentialService,
    DashboardConfig,
    ExecutionContext,
    FlowForgeMiddleware,
    FlowForgeWSGIApp,
    HandlerRegistry,
    InMemoryApiKeyService,
    InMemoryAuditLog,
    InMemoryCheckpointStore,
    InMemoryCredentialRepository,
    InMemoryOutbox,
    InMemoryQueue,
    InMemoryRunRepository,
    InMemorySecretVault,
    InMemoryUsageStore,
    InMemoryWorkflowRepository,
    IdempotencyStore,
    MeteringService,
    NodeExecutionError,
    PortabilityFormatError,
    Principal,
    QueueTask,
    QuotaDefinition,
    QuotaExceededError,
    RunStatus,
    TokenBucketRateLimiter,
    UsageMetric,
    WindowType,
    WorkflowDefinition,
    WorkflowRunner,
    WorkflowRun,
    WorkflowService,
    __version__,
    bundle_from_json,
    bundle_to_json,
    create_bundle,
    mount_dashboard,
    read_bundle,
    register_builtin_nodes,
    write_bundle,
)
from flowforge.scheduling import InMemoryScheduleStore, Scheduler
from flowforge.triggers import RunQueue

UTC = timezone.utc
T0 = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
SECRET = "sk-live-v05-super-secret"
WORKFLOW_ID = "orders-v05"


class TestClock:
    """Deterministic UTC clock usable as both ``clock()`` and ``clock.now()``."""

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


class FloatClock:
    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        return self.value


def invoke_wsgi(
    application: Any,
    method: str,
    path: str,
    *,
    headers: Mapping[str, str] | None = None,
    body: Any | None = None,
) -> tuple[int, dict[str, str], bytes]:
    raw_body = b""
    if isinstance(body, (bytes, bytearray)):
        raw_body = bytes(body)
    elif body is not None:
        raw_body = json.dumps(
            body,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")

    environ: dict[str, Any] = {
        "REQUEST_METHOD": method,
        "PATH_INFO": path,
        "QUERY_STRING": "",
        "wsgi.input": io.BytesIO(raw_body),
        "wsgi.url_scheme": "http",
        "SERVER_NAME": "testserver",
        "SERVER_PORT": "80",
        "CONTENT_LENGTH": str(len(raw_body)),
    }
    if raw_body:
        environ["CONTENT_TYPE"] = "application/json; charset=utf-8"
    for name, value in (headers or {}).items():
        environ["HTTP_" + name.upper().replace("-", "_")] = value

    captured: dict[str, Any] = {}

    def start_response(
        status: str,
        response_headers: list[tuple[str, str]],
        exc_info: Any = None,
    ) -> Any:
        captured["status"] = status
        captured["headers"] = response_headers
        return lambda data: None

    response_body = b"".join(application(environ, start_response))
    status_code = int(captured["status"].split(" ", 1)[0])
    response_headers = {
        name.lower(): value for name, value in captured["headers"]
    }
    return status_code, response_headers, response_body


def response_json(body: bytes) -> dict[str, Any]:
    payload = json.loads(body.decode("utf-8"))
    if not isinstance(payload, dict):
        raise AssertionError("Expected a JSON object response")
    return payload


def workflow_payload(workflow_id: str = WORKFLOW_ID) -> dict[str, Any]:
    return {
        "id": workflow_id,
        "name": "Orders v0.5",
        "version": "1",
        "description": "v0.5 end-to-end workflow",
        "nodes": [
            {
                "id": "start",
                "type": "trigger",
                "name": "Manual trigger",
                "config": {"kind": "manual"},
            },
            {
                "id": "normalize",
                "type": "action",
                "name": "Normalize order",
                "config": {
                    "kind": "json_transform",
                    "source": "{{inputs.order}}",
                    "extract": [
                        {"path": "id", "as": "order_id"},
                        {"path": "customer.name", "as": "customer"},
                        {"path": "total", "as": "total"},
                    ],
                    "filter": {"include": ["order_id", "customer", "total"]},
                    "rename": {"order_id": "orderId"},
                    "output": {
                        "orderId": "orderId",
                        "customer": "customer",
                        "total": "total",
                    },
                },
            },
            {
                "id": "charge",
                "type": "action",
                "name": "Authorized charge",
                "config": {
                    "kind": "credential_probe",
                    "endpoint": "https://api.payments.example/v1/charges",
                    "api_key": "{{credential:payments.api_key}}",
                    "header": (
                        "{{credential:payments.header_prefix}}"
                        "{{credential:payments.api_key}}"
                    ),
                },
            },
        ],
        "edges": [
            {"source": "start", "target": "normalize"},
            {"source": "normalize", "target": "charge"},
        ],
    }


def trigger_payload(
    *,
    request_id: str = "req-v05-e2e",
    idempotency_key: str = "queue-v05-e2e",
) -> dict[str, Any]:
    return {
        "inputs": {
            "order": {
                "id": "ord-100",
                "customer": {"name": "Ada"},
                "total": 125.5,
                "payment_card": "4111111111111111",
            }
        },
        "actor": "operator-1",
        "request_id": request_id,
        "idempotency_key": idempotency_key,
    }


def _build_registry(credentials: CredentialService) -> HandlerRegistry:
    registry = register_builtin_nodes(HandlerRegistry(), sleep_fn=lambda _: None)

    def credential_probe(context: ExecutionContext) -> dict[str, Any]:
        resolved = credentials.resolve_parameters(context.node.config)
        api_key = resolved.get("api_key")
        header = resolved.get("header")
        if not isinstance(api_key, str) or not api_key:
            raise NodeExecutionError(
                "Credential reference did not resolve to a non-empty string",
                details={"field": "api_key"},
            )
        if not isinstance(header, str) or not header:
            raise NodeExecutionError(
                "Credential header template did not resolve",
                details={"field": "header"},
            )
        scheme, separator, header_value = header.partition(" ")
        if not separator or header_value != api_key:
            raise NodeExecutionError(
                "Credential references are inconsistent",
                details={"field": "header"},
            )
        upstream = context.node_inputs.get("normalize")
        order_id = upstream.get("orderId") if isinstance(upstream, Mapping) else None
        return {
            "endpoint": resolved.get("endpoint"),
            "order_id": order_id,
            "header_scheme": scheme,
            "credential_sha256": hashlib.sha256(api_key.encode("utf-8")).hexdigest(),
            "used_credential": True,
        }

    registry.register_kind("action", "credential_probe", credential_probe)
    return registry


class V05Environment:
    """Fully wired in-process FlowForge v0.5 deployment for integration tests."""

    def __init__(self, *, rate_limit_capacity: float = 100.0) -> None:
        self.clock = TestClock()
        self.rate_clock = FloatClock()
        self.audit_log = InMemoryAuditLog()
        self.audit = AuditService(self.audit_log, clock=self.clock)
        self.vault = InMemorySecretVault()
        self.credential_repo = InMemoryCredentialRepository()
        self.credentials = CredentialService(
            self.vault,
            self.credential_repo,
            audit_log=self.audit_log,
            clock=self.clock,
        )
        self.registry = _build_registry(self.credentials)
        self.checkpoint_store = InMemoryCheckpointStore()
        self.runner = CheckpointedWorkflowRunner(
            WorkflowRunner(self.registry, clock=self.clock),
            self.checkpoint_store,
            clock=self.clock,
        )
        self.workflow_repo = InMemoryWorkflowRepository()
        self.outbox = InMemoryOutbox()
        self.run_repo = InMemoryRunRepository(self.outbox)
        self.schedule_store = InMemoryScheduleStore()
        self.scheduler = Scheduler(self.schedule_store, clock=self.clock)
        self.run_queue = RunQueue(clock=self.clock)
        self.service = WorkflowService(
            self.workflow_repo,
            self.runner,
            self.registry,
            run_repository=self.run_repo,
            outbox=self.outbox,
            clock=self.clock,
            scheduler=self.scheduler,
            run_queue=self.run_queue,
        )
        self.task_queue = InMemoryQueue(
            "v05-run-dispatch",
            max_attempts=2,
            visibility_timeout=30,
            base_backoff=0,
            max_backoff=0,
            clock=self.clock,
        )
        self.usage_store = InMemoryUsageStore()
        self.metering = MeteringService(self.usage_store, clock=self.clock)
        self.auth = InMemoryApiKeyService(
            hasher=ApiKeyHasher(iterations=100_000),
            clock=self.clock,
        )
        self.principal = Principal(
            principal_id="operator-1",
            name="Operations",
            scopes=frozenset(
                {"workflows:*", "runs:read", "queue:read"}
            ),
        )
        self.auth.set_principal(self.principal)
        self.api_key_record = self.auth.create_api_key(
            self.principal,
            name="v05-e2e",
            scopes=(
                "workflows:read",
                "workflows:write",
                "runs:read",
                "queue:read",
            ),
        )
        self.api_key = self.api_key_record.api_key
        self.api_key_id = self.api_key_record.key_id
        self.limiter = TokenBucketRateLimiter(
            capacity=rate_limit_capacity,
            refill_rate=1,
            clock=self.rate_clock,
        )
        self.idempotency = IdempotencyStore(ttl_seconds=300, clock=self.clock)
        self.api = FlowForgeWSGIApp(self.service)
        self.secured_api = FlowForgeMiddleware(
            self.api,
            auth=self.auth,
            rate_limiter=self.limiter,
            idempotency_store=self.idempotency,
            audit_log=self.audit_log,
        )
        self.gateway = mount_dashboard(
            self.secured_api,
            DashboardConfig(
                api_base="/api/v1",
                title="FlowForge v0.5 Operations",
            ),
        )

    def issue_key(self, principal_id: str, scopes: tuple[str, ...]) -> str:
        principal = Principal(
            principal_id=principal_id,
            name=principal_id.title(),
            scopes=frozenset(scopes),
        )
        self.auth.set_principal(principal)
        created = self.auth.create_api_key(
            principal,
            name=f"{principal_id}-key",
            scopes=scopes,
        )
        return created.api_key

    def create_credential(self, *, with_header: bool = True) -> None:
        fields = {"api_key": SECRET}
        if with_header:
            fields.update(
                {
                    "header_name": "X-API-Key",
                    "header_prefix": "Bearer ",
                }
            )
        self.credentials.create(
            "payments",
            "api_key",
            fields,
            description="v0.5 E2E credential",
        )

    def backup_service(self) -> BackupService:
        return BackupService(
            workflows=self.workflow_repo,
            runs=self.run_repo,
            schedules=self.schedule_store,
            audit=self.audit_log,
            credentials=self.credential_repo,
            clock=self.clock,
        )

    def dispatch_once(self, *, run_id: str) -> WorkflowRun:
        request = self.run_queue.dequeue()
        if request is None:
            raise AssertionError("manual trigger queue is empty")
        enqueued = self.task_queue.enqueue(
            QueueTask(
                task_id=f"task-{request.request_id}",
                payload={
                    "workflow_id": request.workflow_id,
                    "run_id": run_id,
                    "inputs": request.payload,
                },
                priority=request.priority,
                idempotency_key=request.idempotency_key,
            )
        )
        claimed = self.task_queue.dequeue(consumer="worker-v05")
        if claimed is None:
            raise AssertionError("dispatch queue did not yield a leased task")

        run = self.service.run_workflow(
            request.workflow_id,
            request.payload,
            run_id=run_id,
        )
        succeeded = run.status is RunStatus.SUCCEEDED
        if succeeded:
            self.task_queue.ack(claimed)
            self.run_queue.ack(request)
        else:
            message = run.error.message if run.error is not None else "run failed"
            self.task_queue.nack(claimed, error=message)
            self.run_queue.nack(request)

        self.audit.append(
            "worker-v05",
            "workflow.run",
            "run",
            run.run_id,
            AuditOutcome.SUCCESS if succeeded else AuditOutcome.FAILURE,
            request_id=request.request_id,
            metadata={
                "workflow_id": run.workflow_id,
                "status": run.status.value,
                "node_count": len(run.node_runs),
                "dispatch_duplicate": enqueued.duplicate,
            },
        )
        if succeeded:
            self.metering.record_run(
                principal_id=self.principal.principal_id,
                api_key_id=self.api_key_id,
                node_executions=len(run.node_runs),
                occurred_at=self.clock.now(),
                event_id=f"usage-{run.run_id}",
                metadata={
                    "workflow_id": run.workflow_id,
                    "run_id": run.run_id,
                },
            )
        return run


class V05EndToEndTests(unittest.TestCase):
    def test_version_is_v05(self) -> None:
        self.assertEqual(__version__, "0.10.0")

    def test_full_v05_chain_from_portable_import_to_backup_restore(self) -> None:
        source = V05Environment()
        status, _headers, body = invoke_wsgi(
            source.gateway,
            "POST",
            "/api/v1/workflows",
            headers={API_KEY_HEADER: source.api_key},
            body=workflow_payload(),
        )
        self.assertEqual(status, 201, body)
        created = response_json(body)
        self.assertEqual(created["id"], WORKFLOW_ID)

        exported_workflow = source.workflow_repo.get(WORKFLOW_ID)
        self.assertIsNotNone(exported_workflow)
        assert exported_workflow is not None
        bundle = create_bundle([exported_workflow], exported_at=source.clock.now())
        with tempfile.TemporaryDirectory() as directory:
            bundle_path = Path(directory) / "orders-v05.bundle.json"
            write_bundle(bundle, bundle_path)
            imported = read_bundle(bundle_path)
        self.assertEqual(imported.to_dict(), bundle.to_dict())

        target = V05Environment()
        target.service.create_workflow(imported.workflows[0])
        target.create_credential()
        status, _headers, body = invoke_wsgi(
            target.gateway,
            "POST",
            f"/api/v1/workflows/{WORKFLOW_ID}/trigger",
            headers={
                API_KEY_HEADER: target.api_key,
                IDEMPOTENCY_KEY_HEADER: "http-v05-e2e",
            },
            body=trigger_payload(),
        )
        self.assertEqual(status, 202, body)
        queued = response_json(body)
        self.assertEqual(queued["request_id"], "req-v05-e2e")
        self.assertFalse(queued["duplicate"])

        run = target.dispatch_once(run_id="run-v05-e2e")
        self.assertIs(run.status, RunStatus.SUCCEEDED)
        self.assertEqual(
            run.outputs["normalize"],
            {"orderId": "ord-100", "customer": "Ada", "total": 125.5},
        )
        charge = run.outputs["charge"]
        self.assertEqual(charge["order_id"], "ord-100")
        self.assertEqual(charge["header_scheme"], "Bearer")
        self.assertEqual(
            charge["credential_sha256"],
            hashlib.sha256(SECRET.encode("utf-8")).hexdigest(),
        )
        self.assertTrue(charge["used_credential"])
        self.assertNotIn(SECRET, json.dumps(run.to_dict(), sort_keys=True))

        checkpoint = target.checkpoint_store.load("run-v05-e2e")
        self.assertIsNotNone(checkpoint)
        assert checkpoint is not None
        self.assertIs(checkpoint.phase, CheckpointPhase.COMPLETED)
        self.assertEqual(
            set(checkpoint.completed_node_ids),
            {"start", "normalize", "charge"},
        )
        self.assertNotIn(SECRET, json.dumps(checkpoint.to_dict(), sort_keys=True))

        run_events = target.audit.query(action="workflow.run")
        self.assertEqual(run_events.total, 1)
        self.assertIs(run_events.items[0].outcome, AuditOutcome.SUCCESS)
        self.assertEqual(run_events.items[0].metadata["status"], "succeeded")
        http_events = target.audit.query(action=AUDIT_ACTION)
        self.assertTrue(
            any(event.metadata.get("status_code") == 202 for event in http_events.items)
        )
        self.assertTrue(target.audit.verify_chain().valid)

        usage = target.metering.report(T0, T0 + timedelta(days=1))
        self.assertEqual(usage.total.runs, 1)
        self.assertEqual(usage.total.node_executions, 3)

        status, headers, body = invoke_wsgi(
            target.gateway,
            "GET",
            DASHBOARD_PATH,
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers["content-type"], "text/html; charset=utf-8")
        self.assertIn("FlowForge v0.5 Operations", body.decode("utf-8"))

        backup = target.backup_service()
        zip_backup = backup.export_zip()
        self.assertNotIn(SECRET, backup.export_json())
        with zipfile.ZipFile(io.BytesIO(zip_backup)) as archive:
            for name in archive.namelist():
                self.assertNotIn(SECRET, archive.read(name).decode("utf-8"))

        restored = V05Environment()
        restore_service = restored.backup_service()
        result = restore_service.restore(zip_backup, policy=ConflictPolicy.ERROR)
        self.assertTrue(result.applied)
        self.assertGreater(result.created, 0)
        restored_workflow = restored.workflow_repo.get(WORKFLOW_ID)
        self.assertIsNotNone(restored_workflow)
        assert restored_workflow is not None
        self.assertEqual(restored_workflow.to_dict(), exported_workflow.to_dict())
        restored_run = restored.run_repo.get("run-v05-e2e")
        self.assertIsNotNone(restored_run)
        assert restored_run is not None
        self.assertEqual(restored_run.to_dict(), run.to_dict())
        self.assertTrue(restored.audit.verify_chain().valid)
        self.assertEqual(restored.audit_log.count(), target.audit_log.count())
        restored_credential = restored.credential_repo.get("payments")
        self.assertIsNotNone(restored_credential)
        assert restored_credential is not None
        source_credential = target.credential_repo.get("payments")
        self.assertIsNotNone(source_credential)
        assert source_credential is not None
        self.assertEqual(
            restored_credential.to_dict(),
            source_credential.to_dict(),
        )

    def test_portable_bundle_is_deterministic_and_rejects_duplicates(self) -> None:
        alpha = workflow_payload("alpha-flow")
        zeta = workflow_payload("zeta-flow")
        bundle = create_bundle(
            [
                WorkflowDefinition.from_dict(zeta),
                WorkflowDefinition.from_dict(alpha),
            ],
            exported_at=T0,
        )
        self.assertEqual(
            [workflow.id for workflow in bundle.workflows],
            ["alpha-flow", "zeta-flow"],
        )
        text = bundle_to_json(bundle)
        parsed = bundle_from_json(text)
        self.assertEqual(parsed.to_dict(), bundle.to_dict())

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bundle.json"
            write_bundle(bundle, path)
            self.assertEqual(read_bundle(path).to_dict(), bundle.to_dict())

        document = json.loads(text)
        document["workflows"].append(document["workflows"][0])
        with self.assertRaises(PortabilityFormatError) as caught:
            bundle_from_json(json.dumps(document))
        self.assertEqual(caught.exception.code, "DUPLICATE_BUNDLE_WORKFLOW")

    def test_authenticated_trigger_enforces_scope_and_audits_rejections(self) -> None:
        env = V05Environment()
        env.service.create_workflow(workflow_payload())

        status, _headers, body = invoke_wsgi(
            env.gateway,
            "GET",
            "/api/v1/workflows",
        )
        self.assertEqual(status, 401)
        self.assertEqual(response_json(body)["error"]["code"], "UNAUTHORIZED")

        read_key = env.issue_key("reader-1", ("workflows:read",))
        status, _headers, body = invoke_wsgi(
            env.gateway,
            "POST",
            f"/api/v1/workflows/{WORKFLOW_ID}/trigger",
            headers={API_KEY_HEADER: read_key},
            body=trigger_payload(),
        )
        self.assertEqual(status, 403)
        error = response_json(body)["error"]
        self.assertEqual(error["code"], "INSUFFICIENT_SCOPE")
        self.assertEqual(error["details"], {"required_scope": "workflows:write"})
        self.assertEqual(env.service.queue_stats()["queued"], 0)

        status, _headers, body = invoke_wsgi(
            env.gateway,
            "POST",
            f"/api/v1/workflows/{WORKFLOW_ID}/trigger",
            headers={API_KEY_HEADER: env.api_key},
            body=trigger_payload(request_id="req-authorized"),
        )
        self.assertEqual(status, 202, body)
        self.assertEqual(env.service.queue_stats()["queued"], 1)

        events = env.audit.query(action=AUDIT_ACTION).items
        self.assertEqual(
            [event.outcome for event in events],
            [AuditOutcome.DENIED, AuditOutcome.DENIED, AuditOutcome.SUCCESS],
        )
        self.assertEqual(events[0].actor_id, "anonymous")
        self.assertEqual(events[1].actor_id, "reader-1")
        self.assertEqual(events[2].actor_id, "operator-1")
        self.assertNotIn(env.api_key, json.dumps([event.to_dict() for event in events]))
        self.assertTrue(env.audit.verify_chain().valid)

    def test_http_and_queue_idempotency_prevent_duplicate_dispatch(self) -> None:
        env = V05Environment()
        env.service.create_workflow(workflow_payload())
        payload = trigger_payload(
            request_id="req-idem",
            idempotency_key="queue-idem",
        )

        status, _headers, body = invoke_wsgi(
            env.gateway,
            "POST",
            f"/api/v1/workflows/{WORKFLOW_ID}/trigger",
            headers={
                API_KEY_HEADER: env.api_key,
                IDEMPOTENCY_KEY_HEADER: "http-idem-1",
            },
            body=payload,
        )
        self.assertEqual(status, 202)
        first = response_json(body)
        self.assertFalse(first["duplicate"])

        status, _headers, body = invoke_wsgi(
            env.gateway,
            "POST",
            f"/api/v1/workflows/{WORKFLOW_ID}/trigger",
            headers={
                API_KEY_HEADER: env.api_key,
                IDEMPOTENCY_KEY_HEADER: "http-idem-2",
            },
            body=payload,
        )
        self.assertEqual(status, 202)
        queue_duplicate = response_json(body)
        self.assertTrue(queue_duplicate["duplicate"])
        self.assertEqual(queue_duplicate["request_id"], first["request_id"])

        status, headers, body = invoke_wsgi(
            env.gateway,
            "POST",
            f"/api/v1/workflows/{WORKFLOW_ID}/trigger",
            headers={
                API_KEY_HEADER: env.api_key,
                IDEMPOTENCY_KEY_HEADER: "http-idem-1",
            },
            body=payload,
        )
        self.assertEqual(status, 202)
        self.assertEqual(headers[IDEMPOTENCY_REPLAYED_HEADER.lower()], "true")
        self.assertEqual(response_json(body)["request_id"], first["request_id"])
        self.assertEqual(env.service.queue_stats()["queued"], 1)

    def test_rate_limit_returns_429_and_records_denied_audit(self) -> None:
        env = V05Environment(rate_limit_capacity=1)
        env.service.create_workflow(workflow_payload())

        status, _headers, _body = invoke_wsgi(
            env.gateway,
            "GET",
            "/api/v1/workflows",
            headers={API_KEY_HEADER: env.api_key},
        )
        self.assertEqual(status, 200)
        status, headers, body = invoke_wsgi(
            env.gateway,
            "GET",
            "/api/v1/workflows",
            headers={API_KEY_HEADER: env.api_key},
        )
        self.assertEqual(status, 429)
        self.assertEqual(response_json(body)["error"]["code"], "RATE_LIMITED")
        self.assertEqual(headers["retry-after"], "1")
        events = env.audit.query(action=AUDIT_ACTION).items
        self.assertEqual(
            [event.outcome for event in events],
            [AuditOutcome.SUCCESS, AuditOutcome.DENIED],
        )
        self.assertNotIn(env.api_key, body.decode("utf-8"))

    def test_queue_lease_reclaim_and_completed_checkpoint_resume(self) -> None:
        env = V05Environment()
        workflow = env.service.create_workflow(workflow_payload())
        env.create_credential()

        env.task_queue.enqueue(
            QueueTask(
                task_id="lease-task",
                payload={"workflow_id": WORKFLOW_ID, "run_id": "run-lease"},
                max_attempts=2,
            )
        )
        first_lease = env.task_queue.dequeue(
            consumer="worker-a",
            visibility_timeout=5,
        )
        self.assertIsNotNone(first_lease)
        assert first_lease is not None
        self.assertEqual(first_lease.attempt, 1)

        env.clock.advance(6)
        reclaimed = env.task_queue.dequeue(consumer="worker-b")
        self.assertIsNotNone(reclaimed)
        assert reclaimed is not None
        self.assertEqual(reclaimed.attempt, 2)
        self.assertNotEqual(reclaimed.receipt, first_lease.receipt)
        self.assertFalse(env.task_queue.ack(first_lease))

        run = env.service.run_workflow(
            WORKFLOW_ID,
            {"order": {"id": "ord-lease", "customer": {"name": "Grace"}, "total": 42.0}},
            run_id="run-lease",
        )
        self.assertIs(run.status, RunStatus.SUCCEEDED)
        self.assertTrue(env.task_queue.ack(reclaimed))
        self.assertIsNone(env.task_queue.dequeue())
        self.assertEqual(env.task_queue.dead_letters(), [])

        checkpoint = env.checkpoint_store.load("run-lease")
        self.assertIsNotNone(checkpoint)
        assert checkpoint is not None
        self.assertIs(checkpoint.phase, CheckpointPhase.COMPLETED)
        resumed = env.runner.resume(workflow, run_id="run-lease")
        self.assertEqual(resumed.to_dict(), run.to_dict())
        self.assertNotIn(SECRET, json.dumps(checkpoint.to_dict(), sort_keys=True))

    def test_credential_failure_is_safe_and_keeps_partial_checkpoint(self) -> None:
        env = V05Environment()
        workflow = env.service.create_workflow(workflow_payload())
        env.create_credential(with_header=False)
        status, _headers, _body = invoke_wsgi(
            env.gateway,
            "POST",
            f"/api/v1/workflows/{WORKFLOW_ID}/trigger",
            headers={API_KEY_HEADER: env.api_key},
            body=trigger_payload(request_id="req-cred-fail"),
        )
        self.assertEqual(status, 202)

        run = env.dispatch_once(run_id="run-cred-fail")
        self.assertIs(run.status, RunStatus.FAILED)
        self.assertIn("normalize", run.outputs)
        self.assertIsNotNone(run.error)
        serialized = json.dumps(run.to_dict(), sort_keys=True)
        self.assertNotIn(SECRET, serialized)
        self.assertIn("CREDENTIAL", serialized)

        checkpoint = env.checkpoint_store.load("run-cred-fail")
        self.assertIsNotNone(checkpoint)
        assert checkpoint is not None
        self.assertIn("normalize", checkpoint.completed_node_ids)
        self.assertNotIn("charge", checkpoint.completed_node_ids)
        self.assertNotIn(
            SECRET,
            json.dumps(checkpoint.to_dict(), sort_keys=True),
        )

        charge = next(node for node in workflow.nodes if node.id == "charge")
        with self.assertRaises(CredentialResolutionError) as caught:
            env.credentials.resolve_parameters(charge.config)
        self.assertNotIn(SECRET, repr(caught.exception.to_dict()))
        self.assertTrue(
            all(
                SECRET not in json.dumps(event.to_dict(), sort_keys=True)
                for event in env.audit_log.list(limit=1000)
            )
        )
        self.assertEqual(env.service.queue_stats()["queued"], 1)

    def test_audit_query_and_metering_quota_are_consistent(self) -> None:
        env = V05Environment()
        env.service.create_workflow(workflow_payload())
        env.create_credential()
        status, _headers, _body = invoke_wsgi(
            env.gateway,
            "POST",
            f"/api/v1/workflows/{WORKFLOW_ID}/trigger",
            headers={API_KEY_HEADER: env.api_key},
            body=trigger_payload(request_id="req-meter"),
        )
        self.assertEqual(status, 202)
        run = env.dispatch_once(run_id="run-meter")
        self.assertIs(run.status, RunStatus.SUCCEEDED)

        report = env.metering.report(T0, T0 + timedelta(days=1))
        self.assertEqual(report.total.runs, 1)
        self.assertEqual(report.total.node_executions, 3)
        self.assertEqual(len(report.by_key), 1)

        env.metering.set_quota(
            QuotaDefinition(
                quota_id="daily-runs",
                metric=UsageMetric.RUNS,
                window=WindowType.DAILY,
                limit=1,
            )
        )
        with self.assertRaises(QuotaExceededError) as caught:
            env.metering.check_and_record(
                principal_id=env.principal.principal_id,
                api_key_id=env.api_key_id,
                runs=1,
            )
        self.assertEqual(caught.exception.quota_id, "daily-runs")
        self.assertEqual(len(env.usage_store), 1)

        audit_page = env.audit.query(action="workflow.run")
        self.assertEqual(audit_page.total, 1)
        self.assertIs(audit_page.items[0].outcome, AuditOutcome.SUCCESS)
        self.assertEqual(audit_page.items[0].actor_id, "worker-v05")
        verification = env.audit.verify_chain()
        self.assertTrue(verification.valid)
        self.assertEqual(verification.checked_events, env.audit_log.count())

    def test_mounted_dashboard_assets_and_secured_api_are_reachable(self) -> None:
        env = V05Environment()
        env.service.create_workflow(workflow_payload())

        status, headers, body = invoke_wsgi(
            env.gateway,
            "GET",
            DASHBOARD_PATH,
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers["content-type"], "text/html; charset=utf-8")
        page = body.decode("utf-8")
        for marker in (
            "FlowForge v0.5 Operations",
            'data-api-base="/api/v1"',
            'id="workflow-list"',
            'id="runs-body"',
        ):
            self.assertIn(marker, page)
        self.assertIn("default-src 'none'", headers["content-security-policy"])
        self.assertIn("script-src 'self'", headers["content-security-policy"])
        self.assertNotIn(env.api_key, page)

        status, headers, body = invoke_wsgi(
            env.gateway,
            "GET",
            DASHBOARD_SCRIPT_PATH,
        )
        self.assertEqual(status, 200)
        script = body.decode("utf-8")
        self.assertIn("textContent", script)
        self.assertNotIn("https://", script)

        status, _headers, body = invoke_wsgi(
            env.gateway,
            "GET",
            "/api/v1/workflows",
            headers={API_KEY_HEADER: env.api_key},
        )
        self.assertEqual(status, 200)
        self.assertIn(WORKFLOW_ID, body.decode("utf-8"))

        status, _headers, _body = invoke_wsgi(
            env.gateway,
            "GET",
            "/api/v1/workflows",
        )
        self.assertEqual(status, 401)
        status, _headers, body = invoke_wsgi(env.gateway, "GET", "/health")
        self.assertEqual(status, 200)
        self.assertEqual(response_json(body)["status"], "ok")

    def test_backup_restore_is_integrity_checked_and_idempotent(self) -> None:
        env = V05Environment()
        env.service.create_workflow(workflow_payload())
        env.create_credential()
        status, _headers, _body = invoke_wsgi(
            env.gateway,
            "POST",
            f"/api/v1/workflows/{WORKFLOW_ID}/trigger",
            headers={API_KEY_HEADER: env.api_key},
            body=trigger_payload(request_id="req-backup"),
        )
        self.assertEqual(status, 202)
        run = env.dispatch_once(run_id="run-backup")
        self.assertIs(run.status, RunStatus.SUCCEEDED)

        backup = env.backup_service()
        json_one = backup.export_json()
        json_two = backup.export_json()
        zip_one = backup.export_zip()
        zip_two = backup.export_zip()
        self.assertEqual(json_one, json_two)
        self.assertEqual(zip_one, zip_two)
        self.assertNotIn(SECRET, json_one)
        with zipfile.ZipFile(io.BytesIO(zip_one)) as archive:
            self.assertEqual(
                sorted(archive.namelist()),
                ["manifest.json", "payload.json"],
            )
            for name in archive.namelist():
                self.assertNotIn(SECRET, archive.read(name).decode("utf-8"))

        package = backup.parse_zip(zip_one)
        self.assertEqual(
            package.counts(),
            {
                "workflows": 1,
                "runs": 1,
                "schedules": 0,
                "audit": env.audit_log.count(),
                "credentials": 1,
            },
        )

        restored = V05Environment()
        restore_service = restored.backup_service()
        result = restore_service.restore(zip_one, policy=ConflictPolicy.ERROR)
        self.assertTrue(result.applied)
        self.assertGreater(result.created, 0)
        restored_workflow = restored.workflow_repo.get(WORKFLOW_ID)
        source_workflow = env.workflow_repo.get(WORKFLOW_ID)
        self.assertIsNotNone(restored_workflow)
        self.assertIsNotNone(source_workflow)
        assert restored_workflow is not None
        assert source_workflow is not None
        self.assertEqual(
            restored_workflow.to_dict(),
            source_workflow.to_dict(),
        )
        restored_run = restored.run_repo.get("run-backup")
        self.assertIsNotNone(restored_run)
        assert restored_run is not None
        self.assertEqual(
            restored_run.to_dict(),
            run.to_dict(),
        )
        restored_credential = restored.credential_repo.get("payments")
        source_credential = env.credential_repo.get("payments")
        self.assertIsNotNone(restored_credential)
        self.assertIsNotNone(source_credential)
        assert restored_credential is not None
        assert source_credential is not None
        self.assertEqual(
            restored_credential.to_dict(),
            source_credential.to_dict(),
        )
        self.assertTrue(restored.audit.verify_chain().valid)
        self.assertEqual(restored.audit_log.count(), env.audit_log.count())

        with self.assertRaises(BackupRestoreConflictError):
            restore_service.restore(zip_one, policy=ConflictPolicy.ERROR)
        skipped = restore_service.restore(zip_one, policy=ConflictPolicy.SKIP)
        self.assertFalse(skipped.plan.changed)
        self.assertGreater(skipped.skipped, 0)

        document = json.loads(json_one)
        document["sections"]["workflows"][0]["name"] = "Tampered"
        tampered = json.dumps(document, sort_keys=True, separators=(",", ":"))
        with self.assertRaises(BackupIntegrityError):
            restore_service.restore(tampered, policy=ConflictPolicy.OVERWRITE)
if __name__ == "__main__":
    unittest.main()
