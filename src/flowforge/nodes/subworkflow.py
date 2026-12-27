"""Synchronous sub-workflow action node with cycle and depth guards."""

from __future__ import annotations

import copy
import uuid
from collections.abc import Mapping
from contextvars import ContextVar
from threading import RLock
from typing import Any, Protocol, runtime_checkable

from ..domain.enums import RunStatus
from ..domain.errors import FlowForgeError
from ..domain.models import WorkflowDefinition
from ..engine.context import ExecutionContext
from ..engine.handlers import HandlerRegistry
from ..engine.models import WorkflowRun, _thaw_json
from ..engine.runner import WorkflowRunner
from .errors import NodeConfigError, NodeExecutionError
from .primitives import _resolve_field_spec

DEFAULT_MAX_SUBWORKFLOW_DEPTH = 5
MAX_SUBWORKFLOW_DEPTH = 20

_RESERVED_OUTPUT_FIELDS = frozenset({"child_run_id", "workflow_id", "status"})
_CALL_STATE: ContextVar[tuple[int, tuple[str, ...]] | None] = ContextVar(
    "flowforge_subworkflow_call_state",
    default=None,
)


@runtime_checkable
class SubWorkflowResolver(Protocol):
    """Hexagonal port resolving a workflow definition by ID."""

    def get(self, workflow_id: str) -> WorkflowDefinition | None: ...


class InMemoryWorkflowResolver:
    """Thread-safe in-memory implementation of :class:`SubWorkflowResolver`."""

    def __init__(self) -> None:
        self._lock = RLock()
        self._workflows: dict[str, WorkflowDefinition] = {}

    def register(self, workflow: WorkflowDefinition) -> WorkflowDefinition:
        """Register a workflow definition, rejecting duplicate IDs."""

        if not isinstance(workflow, WorkflowDefinition):
            raise NodeConfigError(
                "InMemoryWorkflowResolver.register expects a WorkflowDefinition",
                details={
                    "field": "workflow",
                    "value_type": type(workflow).__name__,
                },
            )
        with self._lock:
            if workflow.id in self._workflows:
                raise NodeConfigError(
                    f"Workflow {workflow.id!r} is already registered",
                    details={
                        "field": "workflow_id",
                        "workflow_id": workflow.id,
                        "reason": "duplicate_workflow",
                    },
                )
            self._workflows[workflow.id] = workflow
        return workflow

    def get(self, workflow_id: str) -> WorkflowDefinition | None:
        """Return the registered workflow for ``workflow_id`` if present."""

        with self._lock:
            return self._workflows.get(workflow_id)


class SubWorkflowNode:
    """Execute another registered workflow synchronously in the parent run."""

    def __init__(
        self,
        resolver: SubWorkflowResolver | None = None,
        *,
        registry: HandlerRegistry | None = None,
        max_subworkflow_depth: int = DEFAULT_MAX_SUBWORKFLOW_DEPTH,
    ) -> None:
        if resolver is not None and not callable(getattr(resolver, "get", None)):
            raise NodeConfigError(
                "subworkflow_resolver must provide a callable get() method",
                details={
                    "field": "subworkflow_resolver",
                    "value_type": type(resolver).__name__,
                },
            )
        if registry is not None and not isinstance(registry, HandlerRegistry):
            raise NodeConfigError(
                "SubWorkflowNode registry must be a HandlerRegistry",
                details={
                    "field": "registry",
                    "value_type": type(registry).__name__,
                },
            )
        self._resolver = resolver
        self._registry = registry
        self._max_depth = _validate_max_depth(max_subworkflow_depth)

    def __call__(self, context: ExecutionContext) -> dict[str, Any]:
        resolver = self._require_resolver()
        registry = self._require_registry()
        config = context.config
        workflow_id = _require_workflow_id(config.get("workflow_id"))
        output_field = _validate_output_field(config.get("output_field"))

        current_depth, call_chain = _current_call_state(context)
        cycle_chain = (*call_chain, workflow_id)
        if workflow_id in call_chain:
            raise _cycle_error(workflow_id, cycle_chain)

        next_depth = current_depth + 1
        if next_depth > self._max_depth:
            raise NodeExecutionError(
                f"Sub-workflow nesting depth {next_depth} exceeds limit "
                f"{self._max_depth}",
                details={
                    "reason": "subworkflow_depth_exceeded",
                    "workflow_id": workflow_id,
                    "depth": next_depth,
                    "max_subworkflow_depth": self._max_depth,
                    "call_chain": list(cycle_chain),
                },
            )

        child_workflow = resolver.get(workflow_id)
        if child_workflow is None:
            raise NodeConfigError(
                f"Sub-workflow {workflow_id!r} was not found",
                details={
                    "field": "workflow_id",
                    "workflow_id": workflow_id,
                    "reason": "workflow_not_found",
                },
            )
        if not isinstance(child_workflow, WorkflowDefinition):
            raise NodeExecutionError(
                "Sub-workflow resolver returned an invalid definition",
                details={
                    "workflow_id": workflow_id,
                    "reason": "invalid_resolver_result",
                    "value_type": type(child_workflow).__name__,
                },
            )
        if child_workflow.id in call_chain:
            raise _cycle_error(workflow_id, cycle_chain)

        child_inputs = _build_child_inputs(config.get("input"), context)
        child_run_id = uuid.uuid4().hex
        token = _CALL_STATE.set((next_depth, cycle_chain))
        try:
            child_run = WorkflowRunner(registry).run(
                child_workflow,
                child_inputs,
                run_id=child_run_id,
            )
        except Exception as exc:
            raise _child_launch_failure(
                exc,
                workflow_id=workflow_id,
                child_run_id=child_run_id,
            ) from None
        finally:
            _CALL_STATE.reset(token)

        if child_run.status == RunStatus.FAILED:
            raise _child_failure(child_run)

        final_output = _child_final_output(child_workflow, child_run)
        output_key = output_field if output_field is not None else "output"
        return {
            "child_run_id": child_run.run_id,
            "workflow_id": child_run.workflow_id,
            "status": child_run.status.value,
            output_key: _copy_json(final_output),
        }

    def _require_resolver(self) -> SubWorkflowResolver:
        if self._resolver is None:
            raise NodeConfigError(
                "Sub-workflow nodes require a configured subworkflow_resolver; "
                "pass subworkflow_resolver=... to register_builtin_nodes",
                details={
                    "field": "subworkflow_resolver",
                    "reason": "missing_subworkflow_resolver",
                },
            )
        return self._resolver

    def _require_registry(self) -> HandlerRegistry:
        if self._registry is None:
            raise NodeConfigError(
                "Sub-workflow nodes require the parent HandlerRegistry",
                details={"field": "registry", "reason": "missing_registry"},
            )
        return self._registry


def sub_workflow(
    context: ExecutionContext,
    *,
    resolver: SubWorkflowResolver | None = None,
    registry: HandlerRegistry | None = None,
    max_subworkflow_depth: int = DEFAULT_MAX_SUBWORKFLOW_DEPTH,
) -> dict[str, Any]:
    """Run one sub-workflow handler with optional injected dependencies."""

    return SubWorkflowNode(
        resolver,
        registry=registry,
        max_subworkflow_depth=max_subworkflow_depth,
    )(context)


def register_handlers(
    registry: HandlerRegistry,
    *,
    resolver: SubWorkflowResolver | None = None,
    max_subworkflow_depth: int = DEFAULT_MAX_SUBWORKFLOW_DEPTH,
) -> None:
    """Register the synchronous sub-workflow action kind."""

    registry.register_kind(
        "action",
        "sub_workflow",
        SubWorkflowNode(
            resolver,
            registry=registry,
            max_subworkflow_depth=max_subworkflow_depth,
        ),
    )


def _validate_max_depth(value: object) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or value < 0
        or value > MAX_SUBWORKFLOW_DEPTH
    ):
        raise NodeConfigError(
            "max_subworkflow_depth must be an integer between 0 and "
            f"{MAX_SUBWORKFLOW_DEPTH}",
            details={
                "field": "max_subworkflow_depth",
                "value": repr(value),
                "minimum": 0,
                "maximum": MAX_SUBWORKFLOW_DEPTH,
            },
        )
    return value


def _require_workflow_id(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise NodeConfigError(
            "sub_workflow requires a non-empty 'workflow_id'",
            details={"field": "workflow_id", "value": repr(value)},
        )
    return value.strip()


def _validate_output_field(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise NodeConfigError(
            "sub_workflow output_field must be a non-empty string",
            details={"field": "output_field", "value": repr(value)},
        )
    if value in _RESERVED_OUTPUT_FIELDS:
        raise NodeConfigError(
            "sub_workflow output_field conflicts with a reserved metadata field",
            details={
                "field": "output_field",
                "value": value,
                "reserved": sorted(_RESERVED_OUTPUT_FIELDS),
            },
        )
    return value


def _current_call_state(context: ExecutionContext) -> tuple[int, tuple[str, ...]]:
    state = _CALL_STATE.get()
    if state is not None:
        return state
    return 0, (context.workflow.id,)


def _build_child_inputs(spec: Any, context: ExecutionContext) -> dict[str, Any]:
    if spec is None:
        return _copy_json(dict(context.node_inputs))
    if not isinstance(spec, Mapping):
        raise NodeConfigError(
            "sub_workflow 'input' must be a mapping",
            details={"field": "input", "value_type": type(spec).__name__},
        )
    source = context.node_inputs
    resolved: dict[str, Any] = {}
    for target, field_spec in spec.items():
        if not isinstance(target, str) or not target:
            raise NodeConfigError(
                "sub_workflow input target keys must be non-empty strings",
                details={"field": "input", "key": repr(target)},
            )
        resolved[target] = _resolve_field_spec(
            field_spec,
            context,
            source,
            unresolved="error",
        )
    return _copy_json(resolved)


def _child_final_output(
    workflow: WorkflowDefinition,
    run: WorkflowRun,
) -> Any:
    exit_ids = workflow.exit_nodes
    if not exit_ids:
        return {}
    if len(exit_ids) == 1:
        node_run = run.node_runs.get(exit_ids[0])
        if node_run is not None and node_run.status == RunStatus.SUCCEEDED:
            return node_run.output
        return None
    return {
        node_id: run.node_runs[node_id].output
        for node_id in exit_ids
        if node_id in run.node_runs
        and run.node_runs[node_id].status == RunStatus.SUCCEEDED
    }


def _cycle_error(
    workflow_id: str,
    call_chain: tuple[str, ...],
) -> NodeConfigError:
    return NodeConfigError(
        f"Sub-workflow cycle detected at {workflow_id!r}",
        details={
            "reason": "workflow_cycle",
            "workflow_id": workflow_id,
            "call_chain": list(call_chain),
        },
    )


def _child_failure(run: WorkflowRun) -> NodeExecutionError:
    child_error = run.error
    if child_error is not None:
        reason = child_error.details.get("reason")
        if reason == "workflow_cycle":
            raise NodeConfigError(
                child_error.message,
                details=dict(child_error.details),
            )
        if reason == "subworkflow_depth_exceeded":
            raise NodeExecutionError(
                child_error.message,
                details=dict(child_error.details),
            )

    failed_node = next(
        (
            node_run
            for node_run in run.node_runs.values()
            if node_run.status == RunStatus.FAILED
        ),
        None,
    )
    error = child_error or (
        failed_node.error if failed_node is not None else None
    )
    summary = {
        "code": error.code if error is not None else "NODE_EXECUTION_ERROR",
        "error_type": error.error_type if error is not None else "RuntimeError",
        "message": _truncate(
            error.message if error is not None else "Sub-workflow failed"
        ),
    }
    return NodeExecutionError(
        f"Sub-workflow {run.workflow_id!r} failed",
        details={
            "reason": "subworkflow_failed",
            "child_run_id": run.run_id,
            "workflow_id": run.workflow_id,
            "status": run.status.value,
            "failed_node_id": failed_node.node_id if failed_node is not None else None,
            "failed_node_type": (
                failed_node.node_type.value if failed_node is not None else None
            ),
            "error": summary,
        },
    )


def _child_launch_failure(
    exc: BaseException,
    *,
    workflow_id: str,
    child_run_id: str,
) -> NodeExecutionError:
    if isinstance(exc, FlowForgeError):
        code = exc.code
        message = exc.message
    else:
        code = "NODE_EXECUTION_ERROR"
        message = str(exc) or type(exc).__name__
    return NodeExecutionError(
        f"Sub-workflow {workflow_id!r} failed to execute",
        details={
            "reason": "subworkflow_execution_error",
            "child_run_id": child_run_id,
            "workflow_id": workflow_id,
            "error": {
                "code": code,
                "error_type": type(exc).__name__,
                "message": _truncate(message),
            },
        },
    )


def _truncate(text: str, limit: int = 500) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..."


def _copy_json(value: Any) -> Any:
    return copy.deepcopy(_thaw_json(value))


__all__ = [
    "DEFAULT_MAX_SUBWORKFLOW_DEPTH",
    "MAX_SUBWORKFLOW_DEPTH",
    "InMemoryWorkflowResolver",
    "SubWorkflowNode",
    "SubWorkflowResolver",
    "register_handlers",
    "sub_workflow",
]
