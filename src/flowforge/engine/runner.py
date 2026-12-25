"""Topological workflow runner with retries, skip propagation, and events."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from math import isfinite
from typing import Any

from ..domain.enums import RunStatus
from ..domain.errors import ValidationError
from ..domain.models import NodeDefinition, WorkflowDefinition
from .clock import Clock, SystemClock
from .context import ExecutionContext
from .errors import RunDeadlineExceededError
from .events import EventObserver, EventType, ExecutionEvent
from .handlers import HandlerRegistry, NodeHandler
from .models import (
    ErrorRecord,
    NodeResult,
    NodeRun,
    WorkflowRun,
    make_idempotency_key,
    validate_run_id,
)
from .retry import RetryPolicy

LOGGER = logging.getLogger(__name__)


class FailurePolicy(StrEnum):
    """How the runner reacts when a node exhausts its attempts and fails."""

    FAIL_FAST = "fail-fast"
    CONTINUE_ON_ERROR = "continue-on-error"


@dataclass(frozen=True, slots=True)
class _Deadline:
    monotonic_at: float | None = None
    absolute_at: datetime | None = None

    def remaining(self, clock: Clock) -> float | None:
        remaining_values: list[float] = []
        if self.monotonic_at is not None:
            remaining_values.append(self.monotonic_at - clock.monotonic())
        if self.absolute_at is not None:
            remaining_values.append(
                (self.absolute_at - clock.now()).total_seconds()
            )
        return min(remaining_values) if remaining_values else None

    def exceeded(self, clock: Clock) -> bool:
        remaining = self.remaining(clock)
        return remaining is not None and remaining <= 0.0


def _coerce_failure_policy(value: FailurePolicy | str) -> FailurePolicy:
    if isinstance(value, FailurePolicy):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower().replace("_", "-")
        try:
            return FailurePolicy(normalized)
        except ValueError:
            pass
    raise ValidationError(
        f"Unsupported failure policy {value!r}",
        details={
            "field": "failure_policy",
            "value": repr(value),
            "allowed": [policy.value for policy in FailurePolicy],
        },
    )


def _validate_timeout(value: float | None) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValidationError(
            "WorkflowRunner.timeout must be a number",
            details={"field": "timeout", "value": repr(value)},
        )
    timeout = float(value)
    if not isfinite(timeout) or timeout < 0.0:
        raise ValidationError(
            "WorkflowRunner.timeout must be a finite number >= 0",
            details={"field": "timeout", "value": repr(value)},
        )
    return timeout


def _normalize_deadline(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, datetime):
        raise ValidationError(
            "WorkflowRunner.deadline must be a datetime",
            details={"field": "deadline", "value_type": type(value).__name__},
        )
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


class WorkflowRunner:
    """Execute a validated workflow synchronously in deterministic topological order."""

    def __init__(
        self,
        registry: HandlerRegistry,
        *,
        failure_policy: FailurePolicy | str = FailurePolicy.FAIL_FAST,
        retry_policy: RetryPolicy | None = None,
        clock: Clock | None = None,
        timeout: float | None = None,
        deadline: datetime | None = None,
        observers: Sequence[EventObserver] = (),
    ) -> None:
        if not isinstance(registry, HandlerRegistry):
            raise ValidationError(
                "WorkflowRunner.registry must be a HandlerRegistry",
                details={"value_type": type(registry).__name__},
            )
        if retry_policy is not None and not isinstance(retry_policy, RetryPolicy):
            raise ValidationError(
                "WorkflowRunner.retry_policy must be a RetryPolicy",
                details={"value_type": type(retry_policy).__name__},
            )
        if clock is not None and (
            not callable(getattr(clock, "now", None))
            or not callable(getattr(clock, "monotonic", None))
        ):
            raise ValidationError(
                "WorkflowRunner.clock must provide now() and monotonic()",
                details={"value_type": type(clock).__name__},
            )
        if isinstance(observers, (str, bytes)) or not isinstance(observers, Sequence):
            raise ValidationError(
                "WorkflowRunner.observers must be a sequence of callables",
                details={"value_type": type(observers).__name__},
            )
        observer_list = tuple(observers)
        for observer in observer_list:
            if not callable(observer):
                raise ValidationError(
                    "WorkflowRunner observers must be callable",
                    details={"value_type": type(observer).__name__},
                )
        self._registry = registry
        self._failure_policy = _coerce_failure_policy(failure_policy)
        self._retry_policy = retry_policy if retry_policy is not None else RetryPolicy()
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._timeout = _validate_timeout(timeout)
        self._deadline = _normalize_deadline(deadline)
        self._observers: list[EventObserver] = list(observer_list)

    @property
    def registry(self) -> HandlerRegistry:
        return self._registry

    @property
    def failure_policy(self) -> FailurePolicy:
        return self._failure_policy

    @property
    def retry_policy(self) -> RetryPolicy:
        return self._retry_policy

    @property
    def observers(self) -> tuple[EventObserver, ...]:
        return tuple(self._observers)

    def add_observer(self, observer: EventObserver) -> None:
        """Attach an observer callback to receive execution events."""

        if not callable(observer):
            raise ValidationError(
                "WorkflowRunner observer must be callable",
                details={"value_type": type(observer).__name__},
            )
        self._observers.append(observer)

    def run(
        self,
        workflow: WorkflowDefinition,
        inputs: Mapping[str, Any] | None = None,
        *,
        run_id: str | None = None,
    ) -> WorkflowRun:
        """Execute the workflow and return a complete run record."""

        if not isinstance(workflow, WorkflowDefinition):
            raise ValidationError(
                "WorkflowRunner.run expects a WorkflowDefinition",
                details={"value_type": type(workflow).__name__},
            )
        run_inputs = self._normalize_inputs(inputs)
        resolved_run_id = (
            uuid.uuid4().hex if run_id is None else validate_run_id(run_id)
        )

        order = workflow.topological_sort()
        nodes_by_id = {node.id: node for node in workflow.nodes}
        for node_id in order:
            self._registry.get_for_node(nodes_by_id[node_id])

        parents: dict[str, list[str]] = {node_id: [] for node_id in order}
        for edge in workflow.edges:
            parents[edge.target].append(edge.source)
        for parent_ids in parents.values():
            parent_ids.sort()

        node_runs = {
            node_id: NodeRun(
                node_id=node_id,
                node_type=nodes_by_id[node_id].type,
                idempotency_key=make_idempotency_key(
                    workflow.id,
                    resolved_run_id,
                    node_id,
                ),
            )
            for node_id in order
        }
        started_at = self._clock.now()
        started_monotonic = self._clock.monotonic()
        run = WorkflowRun(
            run_id=resolved_run_id,
            workflow_id=workflow.id,
            workflow_version=workflow.version,
            status=RunStatus.RUNNING,
            started_at=started_at,
            inputs=run_inputs,
            node_runs=node_runs,
        )
        run_deadline = _Deadline(
            monotonic_at=(
                started_monotonic + self._timeout
                if self._timeout is not None
                else None
            ),
            absolute_at=self._deadline,
        )
        self._emit(
            EventType.RUN_STARTED,
            run,
            data={"node_count": len(order)},
        )
        if run_deadline.exceeded(self._clock):
            self._finish_run(
                run,
                RunStatus.FAILED,
                started_monotonic=started_monotonic,
                error=self._deadline_error(
                    "Workflow deadline exceeded before execution started"
                ),
            )
            return run

        for node_id in order:
            if run_deadline.exceeded(self._clock):
                self._finish_run(
                    run,
                    RunStatus.FAILED,
                    started_monotonic=started_monotonic,
                    error=self._deadline_error(
                        "Workflow deadline exceeded before starting node",
                        node_id=node_id,
                    ),
                )
                return run

            node = nodes_by_id[node_id]
            node_run = run.node_runs[node_id]
            parent_ids = parents[node_id]
            parent_runs = [run.node_runs[parent_id] for parent_id in parent_ids]
            skip_reason: str | None = None
            if any(parent.status == RunStatus.FAILED for parent in parent_runs):
                skip_reason = "upstream_failed"
            elif parent_runs and all(
                parent.status == RunStatus.SKIPPED for parent in parent_runs
            ):
                skip_reason = "upstream_skipped"
            elif any(parent.status == RunStatus.PENDING for parent in parent_runs):
                skip_reason = "upstream_not_completed"
            elif parent_runs and not any(
                parent.status == RunStatus.SUCCEEDED for parent in parent_runs
            ):
                skip_reason = "upstream_not_succeeded"
            if skip_reason is not None:
                self._skip_node(run, node_run, skip_reason=skip_reason)
                continue

            merged_inputs = {
                parent_id: run.node_runs[parent_id].output
                for parent_id in parent_ids
                if run.node_runs[parent_id].status == RunStatus.SUCCEEDED
            }
            node_outputs = {
                executed_id: executed.output
                for executed_id, executed in run.node_runs.items()
                if executed.status == RunStatus.SUCCEEDED
            }
            context = ExecutionContext(
                run_id=run.run_id,
                workflow=workflow,
                inputs=run.inputs,
                node=node,
                node_inputs=merged_inputs,
                node_outputs=node_outputs,
                idempotency_key=node_run.idempotency_key,
            )
            handler = self._registry.get_for_node(node)
            deadline_failure = self._execute_node(
                handler=handler,
                context=context,
                node_run=node_run,
                run=run,
                deadline=run_deadline,
            )
            if node_run.status == RunStatus.FAILED and (
                deadline_failure
                or self._failure_policy is FailurePolicy.FAIL_FAST
            ):
                self._finish_run(
                    run,
                    RunStatus.FAILED,
                    started_monotonic=started_monotonic,
                    error=node_run.error,
                )
                return run

        if run_deadline.exceeded(self._clock):
            self._finish_run(
                run,
                RunStatus.FAILED,
                started_monotonic=started_monotonic,
                error=self._deadline_error(
                    "Workflow deadline exceeded before run completion"
                ),
            )
            return run

        failed_node = next(
            (
                node_run
                for node_run in run.node_runs.values()
                if node_run.status == RunStatus.FAILED
            ),
            None,
        )
        if failed_node is not None:
            self._finish_run(
                run,
                RunStatus.FAILED,
                started_monotonic=started_monotonic,
                error=failed_node.error,
            )
        elif run.node_runs and all(
            node_run.status == RunStatus.SKIPPED
            for node_run in run.node_runs.values()
        ):
            self._finish_run(
                run,
                RunStatus.SKIPPED,
                started_monotonic=started_monotonic,
            )
        else:
            self._finish_run(
                run,
                RunStatus.SUCCEEDED,
                started_monotonic=started_monotonic,
            )
        return run

    def _execute_node(
        self,
        *,
        handler: NodeHandler,
        context: ExecutionContext,
        node_run: NodeRun,
        run: WorkflowRun,
        deadline: _Deadline,
    ) -> bool:
        node_run.inputs = dict(context.node_inputs)
        node_run.status = RunStatus.RUNNING
        node_run.started_at = self._clock.now()
        started_monotonic = self._clock.monotonic()
        self._emit(
            EventType.NODE_STARTED,
            run,
            node_id=node_run.node_id,
            data={
                "node_type": node_run.node_type.value,
                "idempotency_key": node_run.idempotency_key,
                "attempt": 1,
            },
        )

        last_error: ErrorRecord | None = None
        deadline_failure = False
        for attempt in range(1, self._retry_policy.max_attempts + 1):
            if deadline.exceeded(self._clock):
                deadline_failure = True
                last_error = self._deadline_error(
                    "Workflow deadline exceeded before node attempt",
                    node_id=node_run.node_id,
                    attempt=attempt,
                )
                break
            node_run.attempts = attempt
            try:
                raw_result = handler(context)
                if deadline.exceeded(self._clock):
                    deadline_failure = True
                    last_error = self._deadline_error(
                        "Workflow deadline exceeded while node was executing",
                        node_id=node_run.node_id,
                        attempt=attempt,
                    )
                    break
                result = (
                    raw_result
                    if isinstance(raw_result, NodeResult)
                    else NodeResult.completed(raw_result)
                )
                if result.skipped:
                    self._complete_node(
                        run,
                        node_run,
                        status=RunStatus.SKIPPED,
                        started_monotonic=started_monotonic,
                        skip_reason=result.skip_reason,
                    )
                    return False
                self._complete_node(
                    run,
                    node_run,
                    status=RunStatus.SUCCEEDED,
                    started_monotonic=started_monotonic,
                    output=result.output,
                )
                return False
            except RunDeadlineExceededError as exc:
                deadline_failure = True
                last_error = ErrorRecord.from_exception(
                    exc,
                    node_id=node_run.node_id,
                    attempt=attempt,
                )
                break
            except Exception as exc:
                last_error = ErrorRecord.from_exception(
                    exc,
                    node_id=node_run.node_id,
                    attempt=attempt,
                )
                if attempt >= self._retry_policy.max_attempts:
                    break
                delay = self._retry_policy.delay_for(attempt)
                remaining = deadline.remaining(self._clock)
                if remaining is not None:
                    if remaining <= 0.0:
                        deadline_failure = True
                        last_error = self._deadline_error(
                            "Workflow deadline exceeded before retry",
                            node_id=node_run.node_id,
                            attempt=attempt,
                        )
                        break
                    if delay >= remaining:
                        self._retry_policy.sleep_fn(remaining)
                        deadline_failure = True
                        last_error = self._deadline_error(
                            "Workflow deadline exceeded while waiting to retry",
                            node_id=node_run.node_id,
                            attempt=attempt,
                        )
                        break
                self._retry_policy.sleep_fn(delay)
                if deadline.exceeded(self._clock):
                    deadline_failure = True
                    last_error = self._deadline_error(
                        "Workflow deadline exceeded while waiting to retry",
                        node_id=node_run.node_id,
                        attempt=attempt,
                    )
                    break

        final_error = last_error or ErrorRecord(
            code="NODE_EXECUTION_ERROR",
            error_type="RuntimeError",
            message="Node failed without an error record",
            node_id=node_run.node_id,
            attempt=node_run.attempts,
        )
        self._complete_node(
            run,
            node_run,
            status=RunStatus.FAILED,
            started_monotonic=started_monotonic,
            error=final_error,
        )
        return deadline_failure

    def _complete_node(
        self,
        run: WorkflowRun,
        node_run: NodeRun,
        *,
        status: RunStatus,
        started_monotonic: float,
        output: Any = None,
        error: ErrorRecord | None = None,
        skip_reason: str | None = None,
    ) -> None:
        node_run.status = status
        node_run.finished_at = self._clock.now()
        node_run.duration = max(
            0.0,
            self._clock.monotonic() - started_monotonic,
        )
        node_run.output = output
        node_run.error = error
        node_run.skip_reason = skip_reason
        data: dict[str, Any] = {
            "node_type": node_run.node_type.value,
            "idempotency_key": node_run.idempotency_key,
            "attempts": node_run.attempts,
            "duration": node_run.duration,
        }
        if status == RunStatus.SUCCEEDED:
            data["attempt"] = node_run.attempts
            self._emit(
                EventType.NODE_SUCCEEDED,
                run,
                node_id=node_run.node_id,
                data=data,
            )
        elif status == RunStatus.SKIPPED:
            data["reason"] = skip_reason
            data["attempt"] = node_run.attempts
            self._emit(
                EventType.NODE_SKIPPED,
                run,
                node_id=node_run.node_id,
                data=data,
            )
        else:
            if error is not None:
                data["error"] = error.to_dict()
            data["attempt"] = node_run.attempts
            self._emit(
                EventType.NODE_FAILED,
                run,
                node_id=node_run.node_id,
                data=data,
            )

    def _skip_node(
        self,
        run: WorkflowRun,
        node_run: NodeRun,
        *,
        skip_reason: str,
    ) -> None:
        node_run.status = RunStatus.SKIPPED
        node_run.finished_at = self._clock.now()
        node_run.duration = 0.0
        node_run.skip_reason = skip_reason
        self._emit(
            EventType.NODE_SKIPPED,
            run,
            node_id=node_run.node_id,
            data={
                "node_type": node_run.node_type.value,
                "idempotency_key": node_run.idempotency_key,
                "attempts": node_run.attempts,
                "duration": 0.0,
                "reason": skip_reason,
            },
        )

    def _finish_run(
        self,
        run: WorkflowRun,
        status: RunStatus,
        *,
        started_monotonic: float,
        error: ErrorRecord | None = None,
    ) -> None:
        if error is not None:
            run.error = error
        elif status == RunStatus.FAILED and run.error is None:
            for node_run in run.node_runs.values():
                if node_run.status == RunStatus.FAILED and node_run.error is not None:
                    run.error = node_run.error
                    break
        run.status = status
        run.finished_at = self._clock.now()
        run.duration = max(0.0, self._clock.monotonic() - started_monotonic)
        if status == RunStatus.FAILED:
            event_type = EventType.RUN_FAILED
        elif status == RunStatus.SKIPPED:
            event_type = EventType.RUN_SKIPPED
        elif status == RunStatus.CANCELLED:
            event_type = EventType.RUN_CANCELLED
        else:
            event_type = EventType.RUN_SUCCEEDED
        data: dict[str, Any] = {"duration": run.duration}
        if run.error is not None:
            data["error"] = run.error.to_dict()
        self._emit(event_type, run, data=data)

    def _emit(
        self,
        event_type: EventType,
        run: WorkflowRun,
        *,
        node_id: str | None = None,
        data: Mapping[str, Any] | None = None,
    ) -> None:
        event = ExecutionEvent(
            event_type=event_type,
            run_id=run.run_id,
            workflow_id=run.workflow_id,
            timestamp=self._clock.now(),
            node_id=node_id,
            data=dict(data) if data is not None else {},
        )
        for observer in self._observers:
            try:
                observer(event)
            except Exception:
                LOGGER.exception(
                    "FlowForge event observer failed for %s",
                    event.event_type.value,
                )

    def _deadline_error(
        self,
        message: str,
        *,
        node_id: str | None = None,
        attempt: int | None = None,
    ) -> ErrorRecord:
        return ErrorRecord.from_exception(
            RunDeadlineExceededError(message),
            node_id=node_id,
            attempt=attempt,
        )

    @staticmethod
    def _normalize_inputs(inputs: Mapping[str, Any] | None) -> dict[str, Any]:
        if inputs is None:
            return {}
        if not isinstance(inputs, Mapping):
            raise ValidationError(
                "Workflow inputs must be a mapping",
                details={"field": "inputs", "value_type": type(inputs).__name__},
            )
        for key in inputs:
            if not isinstance(key, str):
                raise ValidationError(
                    "Workflow input keys must be strings",
                    details={"field": "inputs", "key_type": type(key).__name__},
                )
        return dict(inputs)
