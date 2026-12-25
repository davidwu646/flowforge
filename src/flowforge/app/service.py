"""Application service coordinating workflows, execution, and persistence."""

from __future__ import annotations

import uuid
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Generic, TypeVar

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
from .errors import ApplicationError, ConflictError, NotFoundError, ValidationError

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


class WorkflowService:
    """Application boundary for workflow CRUD, validation, and synchronous runs."""

    def __init__(
        self,
        repository: WorkflowRepository | Any,
        runner: WorkflowRunner,
        registry: HandlerRegistry | None = None,
        *,
        run_repository: RunRepository | None = None,
        outbox: OutboxStore | None = None,
        clock: Any | None = None,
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

    @property
    def workflow_repository(self) -> WorkflowRepository:
        return self._workflows

    @property
    def run_repository(self) -> RunRepository:
        return self._runs

    @property
    def registry(self) -> HandlerRegistry:
        return self._registry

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


__all__ = ["Page", "WorkflowService"]
