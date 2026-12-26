"""Application service coordinating workflows, execution, and persistence."""

from __future__ import annotations

import uuid
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from threading import RLock
from typing import Any, Generic, TypeVar
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..domain.enums import RunStatus
from ..domain.errors import FlowForgeError
from ..domain.models import WorkflowDefinition
from ..engine.models import WorkflowRun
from ..engine.runner import WorkflowRunner
from ..engine.handlers import HandlerRegistry
from ..persistence.errors import (
    DuplicateRecordError,
    RecordNotFoundError,
    VersionConflictError,
)
from ..persistence.models import OutboxEvent
from ..persistence.protocols import OutboxStore, RunRepository, WorkflowRepository
from ..scheduling import (
    CronExpression,
    CronParseError,
    DuplicateScheduleError,
    InvalidTimezoneError,
    MisfirePolicy,
    Schedule,
    ScheduleNotFoundError,
    Scheduler,
)
from ..triggers import (
    DEFAULT_MAX_PAYLOAD_BYTES,
    EndpointDisabledError,
    EnqueueResult,
    InvalidPayloadError,
    InvalidSignatureError,
    MethodNotAllowedError,
    PayloadTooLargeError,
    QueueFullError,
    ReplayError,
    RunQueue,
    RunRequest,
    WebhookEndpoint,
    WebhookError,
    WebhookReceiver,
    from_trigger_event,
    from_webhook_event,
    manual_request,
)
from .errors import (
    ApplicationError,
    BadRequestError,
    ConflictError,
    NotFoundError,
    ValidationError,
)

ItemT = TypeVar("ItemT")


@dataclass(frozen=True, slots=True)
class Page(Generic[ItemT]):
    """One page of repository results plus pagination metadata."""

    items: tuple[ItemT, ...]
    total: int
    limit: int
    offset: int

    @property
    def has_more(self) -> bool:
        return self.offset + len(self.items) < self.total

    def __len__(self) -> int:
        return len(self.items)

    def __iter__(self) -> Iterator[ItemT]:
        return iter(self.items)

    def __getitem__(self, index: int) -> ItemT:
        return self.items[index]

    def to_dict(self, serializer: Any | None = None) -> dict[str, Any]:
        def serialize(item: ItemT) -> Any:
            if serializer is not None:
                return serializer(item)
            method = getattr(item, "to_dict", None)
            if callable(method):
                return method()
            return item

        return {
            "items": [serialize(item) for item in self.items],
            "total": self.total,
            "limit": self.limit,
            "offset": self.offset,
            "has_more": self.has_more,
        }


def _validation_error(error: FlowForgeError) -> ValidationError:
    return ValidationError(
        error.message,
        code=error.code,
        details=dict(error.details),
    )


def _bad_request_error(error: FlowForgeError) -> BadRequestError:
    return BadRequestError(
        error.message,
        code=error.code,
        details=dict(error.details),
    )


def schedule_to_dict(schedule: Schedule) -> dict[str, Any]:
    """Serialize a schedule to JSON-compatible primitives."""

    return {
        "schedule_id": schedule.schedule_id,
        "workflow_id": schedule.workflow_id,
        "cron": schedule.cron.expression,
        "timezone": schedule.timezone,
        "enabled": schedule.enabled,
        "misfire_policy": schedule.misfire_policy.value,
        "max_concurrent": schedule.max_concurrent,
    }


def webhook_endpoint_to_dict(endpoint: WebhookEndpoint) -> dict[str, Any]:
    """Serialize a webhook endpoint without ever exposing its secret."""

    return {
        "endpoint_id": endpoint.endpoint_id,
        "workflow_id": endpoint.workflow_id,
        "enabled": endpoint.enabled,
        "allowed_methods": list(endpoint.allowed_methods),
        "max_payload_bytes": endpoint.max_payload_bytes,
        "require_signature": endpoint.require_signature,
    }


def enqueue_result_to_dict(result: EnqueueResult) -> dict[str, Any]:
    """Serialize an enqueue result, including duplicate detection metadata."""

    request = result.request
    return {
        "request_id": request.request_id,
        "workflow_id": request.workflow_id,
        "trigger_type": request.trigger_type,
        "duplicate": result.duplicate,
        "status": "queued",
    }


class WorkflowService:
    """Application boundary for workflows, runs, schedules, and triggers."""

    def __init__(
        self,
        repository: WorkflowRepository | Any,
        runner: WorkflowRunner,
        registry: HandlerRegistry | None = None,
        *,
        run_repository: RunRepository | None = None,
        outbox: OutboxStore | None = None,
        clock: Any | None = None,
        scheduler: Scheduler | None = None,
        run_queue: RunQueue | None = None,
        webhook_receiver: WebhookReceiver | None = None,
    ) -> None:
        if hasattr(repository, "workflows") and hasattr(repository, "runs"):
            self._workflows = repository.workflows
            derived_runs = repository.runs
            derived_outbox = getattr(repository, "outbox", None)
        else:
            self._workflows = repository
            derived_runs = None
            derived_outbox = None

        self._runs = run_repository if run_repository is not None else derived_runs
        if self._runs is None:
            raise ValueError(
                "WorkflowService requires a combined store or run_repository"
            )
        self._outbox = outbox if outbox is not None else derived_outbox
        self._runner = runner
        self._registry = registry if registry is not None else getattr(
            runner,
            "registry",
            None,
        )
        if self._registry is None:
            raise ValueError("WorkflowService requires a node registry")
        self._clock = clock if clock is not None else getattr(runner, "clock", None)
        clock_like = (
            self._clock
            if callable(self._clock)
            or callable(getattr(self._clock, "now", None))
            else None
        )
        clock_now = (
            getattr(clock_like, "now", None)
            if clock_like is not None and not callable(clock_like)
            else clock_like
        )
        self._scheduler = (
            scheduler if scheduler is not None else Scheduler(clock=clock_now)
        )
        self._run_queue = (
            run_queue if run_queue is not None else RunQueue(clock=clock_like)
        )
        self._webhook_receiver = (
            webhook_receiver
            if webhook_receiver is not None
            else WebhookReceiver(clock=clock_like)
        )
        self._webhook_endpoints: dict[str, WebhookEndpoint] = {}
        self._webhook_lock = RLock()

    @property
    def workflow_repository(self) -> WorkflowRepository:
        return self._workflows

    @property
    def run_repository(self) -> RunRepository:
        return self._runs

    @property
    def registry(self) -> HandlerRegistry:
        return self._registry

    @property
    def scheduler(self) -> Scheduler:
        return self._scheduler

    @property
    def run_queue(self) -> RunQueue:
        return self._run_queue

    @property
    def webhook_receiver(self) -> WebhookReceiver:
        return self._webhook_receiver

    def validate_workflow(
        self,
        definition: WorkflowDefinition | Mapping[str, Any],
    ) -> WorkflowDefinition:
        """Validate graph structure and ensure every node has a registered handler."""

        try:
            if isinstance(definition, WorkflowDefinition):
                workflow = definition
            elif isinstance(definition, Mapping):
                workflow = WorkflowDefinition.from_dict(definition)
            else:
                raise ValidationError(
                    "Workflow definition must be an object or WorkflowDefinition",
                    details={"value_type": type(definition).__name__},
                )
            workflow.validate()
            for node in workflow.nodes:
                self._registry.get_for_node(node)
        except ValidationError:
            raise
        except FlowForgeError as error:
            raise _validation_error(error) from error
        return workflow

    def create_workflow(
        self,
        definition: WorkflowDefinition | Mapping[str, Any],
    ) -> WorkflowDefinition:
        workflow = self.validate_workflow(definition)
        if self._workflows.get(workflow.id) is not None:
            raise ConflictError(
                f"Workflow {workflow.id!r} already exists",
                code="WORKFLOW_ALREADY_EXISTS",
                details={"resource": "workflow", "id": workflow.id},
            )
        try:
            self._workflows.save(workflow)
        except (VersionConflictError, DuplicateRecordError) as error:
            raise ConflictError(
                error.message,
                code=error.code,
                details=dict(error.details),
            ) from error
        except FlowForgeError as error:
            raise _validation_error(error) from error
        return workflow

    def get_workflow(self, workflow_id: str) -> WorkflowDefinition:
        workflow = self._workflows.get(workflow_id)
        if workflow is None:
            raise NotFoundError("Workflow", workflow_id)
        return workflow

    def list_workflows(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> Page[WorkflowDefinition]:
        normalized_limit, normalized_offset = self._validate_pagination(limit, offset)
        try:
            items = self._workflows.list(
                limit=normalized_limit,
                offset=normalized_offset,
            )
            total = self._workflows.count()
        except FlowForgeError as error:
            raise _validation_error(error) from error
        return Page(
            items=tuple(items),
            total=total,
            limit=normalized_limit,
            offset=normalized_offset,
        )

    def update_workflow(
        self,
        workflow_id: str,
        definition: WorkflowDefinition | Mapping[str, Any],
        *,
        expected_version: int | None = None,
    ) -> WorkflowDefinition:
        current = self._workflows.get_with_version(workflow_id)
        if current is None:
            raise NotFoundError("Workflow", workflow_id)

        candidate: Any = definition
        if isinstance(definition, Mapping) and "id" not in definition:
            candidate = dict(definition)
            candidate["id"] = workflow_id
        workflow = self.validate_workflow(candidate)
        if workflow.id != workflow_id:
            raise ValidationError(
                "Workflow id in request body must match the URL path",
                details={
                    "field": "id",
                    "path_id": workflow_id,
                    "body_id": workflow.id,
                },
            )

        current_version = current[1]
        version_to_check = (
            current_version if expected_version is None else expected_version
        )
        try:
            self._workflows.save(workflow, expected_version=version_to_check)
        except VersionConflictError as error:
            raise ConflictError(
                error.message,
                code=error.code,
                details=dict(error.details),
            ) from error
        except FlowForgeError as error:
            raise _validation_error(error) from error
        return workflow

    def delete_workflow(
        self,
        workflow_id: str,
        *,
        expected_version: int | None = None,
    ) -> None:
        current = self._workflows.get_with_version(workflow_id)
        if current is None:
            raise NotFoundError("Workflow", workflow_id)
        version_to_check = (
            current[1] if expected_version is None else expected_version
        )
        try:
            deleted = self._workflows.delete(
                workflow_id,
                expected_version=version_to_check,
            )
        except VersionConflictError as error:
            raise ConflictError(
                error.message,
                code=error.code,
                details=dict(error.details),
            ) from error
        except FlowForgeError as error:
            raise _validation_error(error) from error
        if not deleted:
            raise NotFoundError("Workflow", workflow_id)

    def run_workflow(
        self,
        workflow_id: str,
        inputs: Mapping[str, Any] | None = None,
        *,
        run_id: str | None = None,
    ) -> WorkflowRun:
        workflow = self.get_workflow(workflow_id)
        if inputs is not None and not isinstance(inputs, Mapping):
            raise ValidationError(
                "Workflow inputs must be a mapping",
                details={"field": "inputs", "value_type": type(inputs).__name__},
            )
        if run_id is not None and self._runs.get(run_id) is not None:
            raise ConflictError(
                f"Run {run_id!r} already exists",
                code="RUN_ALREADY_EXISTS",
                details={"resource": "run", "id": run_id},
            )
        try:
            run = self._runner.run(workflow, inputs, run_id=run_id)
        except FlowForgeError as error:
            raise _validation_error(error) from error

        event = self._build_run_event(run)
        self._persist_run_with_event(run, event)
        return run

    def get_run(self, run_id: str) -> WorkflowRun:
        run = self._runs.get(run_id)
        if run is None:
            raise NotFoundError("Run", run_id)
        return run

    def list_runs(
        self,
        *,
        workflow_id: str | None = None,
        status: RunStatus | str | None = None,
        started_after: datetime | None = None,
        started_before: datetime | None = None,
        finished_after: datetime | None = None,
        finished_before: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> Page[WorkflowRun]:
        normalized_limit, normalized_offset = self._validate_pagination(limit, offset)
        normalized_status: RunStatus | None = None
        if status is not None:
            try:
                normalized_status = RunStatus(status)
            except (TypeError, ValueError) as error:
                raise ValidationError(
                    "Unknown run status filter",
                    details={"field": "status", "value": str(status)},
                ) from error
        time_filters = {
            "started_after": started_after,
            "started_before": started_before,
            "finished_after": finished_after,
            "finished_before": finished_before,
        }
        for field_name, value in time_filters.items():
            if value is not None and not isinstance(value, datetime):
                raise ValidationError(
                    f"{field_name} must be an ISO timestamp",
                    details={"field": field_name, "value": repr(value)},
                )

        try:
            items = self._runs.list(
                workflow_id=workflow_id,
                status=normalized_status,
                started_after=started_after,
                started_before=started_before,
                finished_after=finished_after,
                finished_before=finished_before,
                limit=normalized_limit,
                offset=normalized_offset,
            )
            total = self._runs.count(
                workflow_id=workflow_id,
                status=normalized_status,
                started_after=started_after,
                started_before=started_before,
                finished_after=finished_after,
                finished_before=finished_before,
            )
        except FlowForgeError as error:
            raise _validation_error(error) from error
        return Page(
            items=tuple(items),
            total=total,
            limit=normalized_limit,
            offset=normalized_offset,
        )

    def create_schedule(self, payload: Mapping[str, Any]) -> Schedule:
        """Validate and register a cron schedule."""

        if not isinstance(payload, Mapping):
            raise BadRequestError(
                "Schedule request must be a JSON object",
                code="VALIDATION_ERROR",
                details={"value_type": type(payload).__name__},
            )
        raw_schedule_id = payload.get("schedule_id")
        if raw_schedule_id is None:
            raw_schedule_id = payload.get("id")
        if raw_schedule_id is None:
            raw_schedule_id = uuid.uuid4().hex
        if not isinstance(raw_schedule_id, str) or not raw_schedule_id.strip():
            raise BadRequestError(
                "schedule_id must be a non-empty string",
                code="VALIDATION_ERROR",
                details={"field": "schedule_id"},
            )
        workflow_id = payload.get("workflow_id")
        if not isinstance(workflow_id, str) or not workflow_id.strip():
            raise BadRequestError(
                "workflow_id must be a non-empty string",
                code="VALIDATION_ERROR",
                details={"field": "workflow_id"},
            )

        raw_cron = payload.get("cron")
        if raw_cron is None:
            raise BadRequestError(
                "Invalid cron expression: is required",
                code="CRON_PARSE_ERROR",
                details={"field": "cron", "reason": "is required"},
            )
        if isinstance(raw_cron, CronExpression):
            cron = raw_cron
        elif isinstance(raw_cron, str):
            try:
                cron = CronExpression.parse(raw_cron)
            except CronParseError as error:
                raise _bad_request_error(error) from error
        else:
            raise BadRequestError(
                "Invalid cron expression: must be a string",
                code="CRON_PARSE_ERROR",
                details={
                    "field": "cron",
                    "reason": "must be a string",
                    "value_type": type(raw_cron).__name__,
                },
            )

        raw_timezone = payload.get("timezone", "UTC")
        timezone_name = (
            raw_timezone.strip() if isinstance(raw_timezone, str) else ""
        )
        if not timezone_name:
            raise _bad_request_error(InvalidTimezoneError(raw_timezone))
        try:
            ZoneInfo(timezone_name)
        except (ZoneInfoNotFoundError, ValueError) as error:
            raise _bad_request_error(InvalidTimezoneError(timezone_name)) from error

        try:
            schedule = Schedule(
                schedule_id=raw_schedule_id,
                workflow_id=workflow_id,
                cron=cron,
                timezone=timezone_name,
                enabled=payload.get("enabled", True),
                misfire_policy=payload.get("misfire_policy", MisfirePolicy.SKIP),
                max_concurrent=payload.get("max_concurrent", 1),
            )
        except FlowForgeError as error:
            raise _bad_request_error(error) from error

        try:
            self._scheduler.register(schedule)
        except DuplicateScheduleError as error:
            raise ConflictError(
                error.message,
                code=error.code,
                details=dict(error.details),
            ) from error
        except FlowForgeError as error:
            raise _bad_request_error(error) from error
        return schedule

    def get_schedule(self, schedule_id: str) -> Schedule:
        schedule = self._scheduler.get(schedule_id)
        if schedule is None:
            raise NotFoundError("Schedule", schedule_id)
        return schedule

    def list_schedules(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> Page[Schedule]:
        normalized_limit, normalized_offset = self._validate_pagination(limit, offset)
        schedules = self._scheduler.list_schedules()
        items = schedules[normalized_offset : normalized_offset + normalized_limit]
        return Page(
            items=tuple(items),
            total=len(schedules),
            limit=normalized_limit,
            offset=normalized_offset,
        )

    def enable_schedule(self, schedule_id: str) -> Schedule:
        try:
            return self._scheduler.enable(schedule_id)
        except ScheduleNotFoundError as error:
            raise NotFoundError(
                "Schedule",
                schedule_id,
                message=error.message,
            ) from error
        except FlowForgeError as error:
            raise _bad_request_error(error) from error

    def disable_schedule(self, schedule_id: str) -> Schedule:
        try:
            return self._scheduler.disable(schedule_id)
        except ScheduleNotFoundError as error:
            raise NotFoundError(
                "Schedule",
                schedule_id,
                message=error.message,
            ) from error
        except FlowForgeError as error:
            raise _bad_request_error(error) from error

    def delete_schedule(self, schedule_id: str) -> None:
        try:
            deleted = self._scheduler.unregister(schedule_id)
        except FlowForgeError as error:
            raise _bad_request_error(error) from error
        if not deleted:
            raise NotFoundError("Schedule", schedule_id)

    def next_schedule_run(
        self,
        schedule_id: str,
        *,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        schedule = self.get_schedule(schedule_id)
        next_run: datetime | None = None
        if schedule.enabled:
            try:
                next_run = self._scheduler.next_fire_times(now).get(schedule_id)
            except InvalidTimezoneError as error:
                raise _bad_request_error(error) from error
            except FlowForgeError as error:
                raise _validation_error(error) from error
        return {
            "schedule_id": schedule.schedule_id,
            "workflow_id": schedule.workflow_id,
            "cron": schedule.cron.expression,
            "timezone": schedule.timezone,
            "enabled": schedule.enabled,
            "next_run": (
                next_run.astimezone(timezone.utc).isoformat()
                if next_run is not None
                else None
            ),
        }

    def enqueue_due_schedules(
        self,
        *,
        now: datetime | None = None,
        last_tick: datetime | None = None,
    ) -> list[EnqueueResult]:
        """Compute due schedule triggers and enqueue them as run requests."""

        try:
            events = self._scheduler.due_schedules(now=now, last_tick=last_tick)
        except InvalidTimezoneError as error:
            raise _bad_request_error(error) from error
        except FlowForgeError as error:
            raise _validation_error(error) from error
        results: list[EnqueueResult] = []
        for event in events:
            try:
                request = from_trigger_event(event)
            except FlowForgeError as error:
                raise _validation_error(error) from error
            results.append(self._enqueue(request))
        return results

    def register_webhook_endpoint(
        self,
        payload: Mapping[str, Any],
    ) -> WebhookEndpoint:
        """Register a webhook endpoint; the secret is stored but never returned."""

        if not isinstance(payload, Mapping):
            raise ValidationError(
                "Webhook endpoint request must be a JSON object",
                details={"value_type": type(payload).__name__},
            )
        try:
            endpoint_id = payload.get("endpoint_id")
            if endpoint_id is None:
                endpoint_id = payload.get("id")
            endpoint = WebhookEndpoint(
                endpoint_id=endpoint_id,
                workflow_id=payload.get("workflow_id"),
                secret=payload.get("secret", ""),
                enabled=payload.get("enabled", True),
                allowed_methods=payload.get("allowed_methods", ("POST",)),
                max_payload_bytes=payload.get(
                    "max_payload_bytes",
                    DEFAULT_MAX_PAYLOAD_BYTES,
                ),
                require_signature=payload.get("require_signature", True),
            )
        except FlowForgeError as error:
            raise _validation_error(error) from error
        with self._webhook_lock:
            if endpoint.endpoint_id in self._webhook_endpoints:
                raise ConflictError(
                    f"Webhook endpoint {endpoint.endpoint_id!r} already exists",
                    code="WEBHOOK_ENDPOINT_ALREADY_EXISTS",
                    details={
                        "resource": "webhook_endpoint",
                        "id": endpoint.endpoint_id,
                    },
                )
            self._webhook_endpoints[endpoint.endpoint_id] = endpoint
        return endpoint

    def list_webhook_endpoints(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> Page[WebhookEndpoint]:
        normalized_limit, normalized_offset = self._validate_pagination(limit, offset)
        with self._webhook_lock:
            endpoints = sorted(
                self._webhook_endpoints.values(),
                key=lambda endpoint: endpoint.endpoint_id,
            )
        items = endpoints[normalized_offset : normalized_offset + normalized_limit]
        return Page(
            items=tuple(items),
            total=len(endpoints),
            limit=normalized_limit,
            offset=normalized_offset,
        )

    def get_webhook_endpoint(self, endpoint_id: str) -> WebhookEndpoint:
        with self._webhook_lock:
            endpoint = self._webhook_endpoints.get(endpoint_id)
        if endpoint is None:
            raise NotFoundError("Webhook endpoint", endpoint_id)
        return endpoint

    def receive_webhook(
        self,
        endpoint_id: str,
        method: str,
        headers: Mapping[str, str],
        raw_body: bytes,
    ) -> EnqueueResult:
        endpoint = self.get_webhook_endpoint(endpoint_id)
        try:
            event = self._webhook_receiver.receive(
                endpoint,
                method,
                headers,
                raw_body,
            )
        except EndpointDisabledError as error:
            raise ApplicationError(
                error.message,
                code=error.code,
                details=dict(error.details),
                status_code=404,
            ) from error
        except (InvalidSignatureError, ReplayError) as error:
            raise ApplicationError(
                error.message,
                code=error.code,
                details=dict(error.details),
                status_code=401,
            ) from error
        except MethodNotAllowedError as error:
            raise ApplicationError(
                error.message,
                code=error.code,
                details=dict(error.details),
                status_code=405,
            ) from error
        except PayloadTooLargeError as error:
            raise ApplicationError(
                error.message,
                code=error.code,
                details=dict(error.details),
                status_code=413,
            ) from error
        except InvalidPayloadError as error:
            raise ApplicationError(
                error.message,
                code=error.code,
                details=dict(error.details),
                status_code=400,
            ) from error
        except WebhookError as error:
            raise ApplicationError(
                error.message,
                code=error.code,
                details=dict(error.details),
                status_code=400,
            ) from error
        except FlowForgeError as error:
            raise _validation_error(error) from error
        try:
            request = from_webhook_event(event)
        except FlowForgeError as error:
            raise _validation_error(error) from error
        return self._enqueue(request)

    def enqueue_workflow_run(
        self,
        workflow_id: str,
        inputs: Mapping[str, Any] | None = None,
        *,
        actor: str = "api",
        priority: int = 0,
        request_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> EnqueueResult:
        self.get_workflow(workflow_id)
        if inputs is not None and not isinstance(inputs, Mapping):
            raise ValidationError(
                "Workflow inputs must be a mapping",
                details={"field": "inputs", "value_type": type(inputs).__name__},
            )
        try:
            request = manual_request(
                workflow_id,
                inputs,
                actor,
                priority=priority,
                request_id=request_id,
                idempotency_key=idempotency_key,
                clock=self._clock,
            )
        except FlowForgeError as error:
            raise _validation_error(error) from error
        return self._enqueue(request)

    def queue_stats(self) -> dict[str, int]:
        return self._run_queue.stats()

    def _enqueue(self, request: RunRequest) -> EnqueueResult:
        try:
            return self._run_queue.enqueue(request)
        except QueueFullError as error:
            raise ApplicationError(
                error.message,
                code=error.code,
                details=dict(error.details),
                status_code=503,
            ) from error
        except FlowForgeError as error:
            raise _validation_error(error) from error

    @staticmethod
    def _validate_pagination(limit: int, offset: int) -> tuple[int, int]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise ValidationError(
                "limit must be a positive integer",
                details={"field": "limit", "value": limit},
            )
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ValidationError(
                "offset must be a non-negative integer",
                details={"field": "offset", "value": offset},
            )
        return limit, offset

    def _build_run_event(self, run: WorkflowRun) -> OutboxEvent:
        created_at = (
            run.finished_at
            if run.finished_at is not None
            else datetime.now(timezone.utc)
        )
        return OutboxEvent(
            id=uuid.uuid4().hex,
            aggregate="run",
            event_type=f"run.{run.status.value}",
            payload={
                "run_id": run.run_id,
                "workflow_id": run.workflow_id,
                "workflow_version": run.workflow_version,
                "status": run.status.value,
                "started_at": (
                    run.started_at.isoformat() if run.started_at is not None else None
                ),
                "finished_at": (
                    run.finished_at.isoformat()
                    if run.finished_at is not None
                    else None
                ),
            },
            created_at=created_at,
        )

    def _persist_run_with_event(self, run: WorkflowRun, event: OutboxEvent) -> None:
        atomic_save = getattr(self._runs, "save_run_with_events", None)
        try:
            if callable(atomic_save):
                atomic_save(run, (event,), expected_version=0)
                return
            if self._outbox is None:
                raise ApplicationError(
                    "Run repository does not support atomic outbox writes"
                )
            self._runs.save(run, expected_version=0)
            self._outbox.enqueue(event)
        except ApplicationError:
            raise
        except (VersionConflictError, DuplicateRecordError) as error:
            raise ConflictError(
                error.message,
                code=error.code,
                details=dict(error.details),
            ) from error
        except RecordNotFoundError as error:
            raise NotFoundError("Run", run.run_id, message=error.message) from error
        except FlowForgeError as error:
            raise _validation_error(error) from error


__all__ = [
    "Page",
    "WorkflowService",
    "enqueue_result_to_dict",
    "schedule_to_dict",
    "webhook_endpoint_to_dict",
]
