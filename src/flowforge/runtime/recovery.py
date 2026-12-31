from __future__ import annotations

import json
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from .executor import CompiledWorkflow, ExecutionResult, NodeExecutor, NodeStatus
from .models import (
    RecoveryNodeState,
    RecoveryValidationError,
    RunStatus,
    SnapshotError,
    UnsupportedSnapshotVersionError,
    freeze_value,
    thaw_value,
)


SNAPSHOT_VERSION = 1


@dataclass(frozen=True)
class NodeSnapshot:
    node_id: str
    status: RecoveryNodeState | str = RecoveryNodeState.PENDING
    output: Any = None
    attempts: int = 0
    error: str | None = None
    idempotent: bool = False
    idempotency_key: str | None = None
    started_at: float | None = None
    finished_at: float | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.node_id, str) or not self.node_id:
            raise RecoveryValidationError("node snapshot id must be a non-empty string")
        try:
            status = RecoveryNodeState(self.status)
        except ValueError as exc:
            raise RecoveryValidationError(f"invalid node snapshot status: {self.status!r}") from exc
        object.__setattr__(self, "status", status)
        if isinstance(self.attempts, bool) or not isinstance(self.attempts, int) or self.attempts < 0:
            raise RecoveryValidationError("node attempts must be a non-negative integer")
        if not isinstance(self.idempotent, bool):
            raise RecoveryValidationError("node idempotent must be a boolean")
        if self.idempotency_key is not None and not isinstance(self.idempotency_key, str):
            raise RecoveryValidationError("idempotency_key must be a string or None")
        if not isinstance(self.metadata, Mapping):
            raise RecoveryValidationError("node metadata must be a mapping")
        object.__setattr__(self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def completed(self) -> bool:
        return self.status is RecoveryNodeState.COMPLETED

    @property
    def rerunnable(self) -> bool:
        return self.status is not RecoveryNodeState.RUNNING or self.idempotent

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "status": self.status.value,
            "output": thaw_value(self.output),
            "attempts": self.attempts,
            "error": self.error,
            "idempotent": self.idempotent,
            "idempotency_key": self.idempotency_key,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "metadata": thaw_value(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> NodeSnapshot:
        if not isinstance(data, Mapping):
            raise RecoveryValidationError("node snapshot must be a mapping")
        return cls(
            node_id=data.get("node_id", data.get("id")),
            status=data.get("status", RecoveryNodeState.PENDING),
            output=data.get("output"),
            attempts=data.get("attempts", 0),
            error=data.get("error"),
            idempotent=data.get("idempotent", False),
            idempotency_key=data.get("idempotency_key"),
            started_at=data.get("started_at"),
            finished_at=data.get("finished_at"),
            metadata=data.get("metadata", {}),
        )


@dataclass(frozen=True)
class RunSnapshot:
    run_id: str
    workflow_id: str
    nodes: Mapping[str, NodeSnapshot]
    node_order: tuple[str, ...]
    status: RunStatus | str = RunStatus.RUNNING
    inputs: Mapping[str, Any] = field(default_factory=dict)
    attempt: int = 0
    error: str | None = None
    created_at: float = 0.0
    updated_at: float = 0.0
    version: int = SNAPSHOT_VERSION
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.run_id, str) or not self.run_id:
            raise RecoveryValidationError("snapshot run_id must be a non-empty string")
        if not isinstance(self.workflow_id, str) or not self.workflow_id:
            raise RecoveryValidationError("snapshot workflow_id must be a non-empty string")
        if isinstance(self.version, bool) or not isinstance(self.version, int) or self.version != SNAPSHOT_VERSION:
            raise UnsupportedSnapshotVersionError(f"unsupported snapshot version: {self.version!r}")
        try:
            status = RunStatus(self.status)
        except ValueError as exc:
            raise RecoveryValidationError(f"invalid snapshot run status: {self.status!r}") from exc
        object.__setattr__(self, "status", status)
        if isinstance(self.attempt, bool) or not isinstance(self.attempt, int) or self.attempt < 0:
            raise RecoveryValidationError("snapshot attempt must be a non-negative integer")
        if not isinstance(self.nodes, Mapping):
            raise RecoveryValidationError("snapshot nodes must be a mapping")
        normalized: dict[str, NodeSnapshot] = {}
        for node_id, value in self.nodes.items():
            node = value if isinstance(value, NodeSnapshot) else NodeSnapshot.from_dict(value)
            if node.node_id != node_id:
                raise RecoveryValidationError(f"node snapshot key {node_id!r} does not match node_id {node.node_id!r}")
            normalized[node_id] = node
        order = tuple(self.node_order) if self.node_order else tuple(normalized)
        if set(order) != set(normalized) or len(order) != len(normalized):
            raise RecoveryValidationError("node_order must contain every snapshot node exactly once")
        if not isinstance(self.inputs, Mapping) or not isinstance(self.metadata, Mapping):
            raise RecoveryValidationError("snapshot inputs and metadata must be mappings")
        object.__setattr__(self, "nodes", MappingProxyType(normalized))
        object.__setattr__(self, "node_order", order)
        object.__setattr__(self, "inputs", MappingProxyType(dict(self.inputs)))
        object.__setattr__(self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def schema_version(self) -> int:
        return self.version

    @property
    def completed_nodes(self) -> tuple[str, ...]:
        return tuple(node_id for node_id in self.node_order if self.nodes[node_id].status is RecoveryNodeState.COMPLETED)

    @property
    def completed_outputs(self) -> dict[str, Any]:
        return {node_id: thaw_value(self.nodes[node_id].output) for node_id in self.completed_nodes}

    def node(self, node_id: str) -> NodeSnapshot:
        try:
            return self.nodes[node_id]
        except KeyError as exc:
            raise RecoveryValidationError(f"node {node_id!r} is not present in snapshot") from exc

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "run_id": self.run_id,
            "workflow_id": self.workflow_id,
            "status": self.status.value,
            "attempt": self.attempt,
            "error": self.error,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "inputs": thaw_value(self.inputs),
            "node_order": list(self.node_order),
            "nodes": {node_id: self.nodes[node_id].to_dict() for node_id in self.node_order},
            "metadata": thaw_value(self.metadata),
        }

    def to_json(self, *, indent: int | None = None) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, indent=indent, separators=None if indent else (",", ":"))

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RunSnapshot:
        if not isinstance(data, Mapping):
            raise RecoveryValidationError("snapshot must be a mapping")
        version = data.get("version", data.get("schema_version"))
        if isinstance(version, bool) or not isinstance(version, int) or version != SNAPSHOT_VERSION:
            raise UnsupportedSnapshotVersionError(f"unsupported snapshot version: {version!r}")
        raw_nodes = data.get("nodes", {})
        if not isinstance(raw_nodes, Mapping):
            raise RecoveryValidationError("snapshot nodes must be a mapping")
        nodes = {node_id: NodeSnapshot.from_dict(value) for node_id, value in raw_nodes.items()}
        node_order = tuple(data.get("node_order", nodes.keys()))
        return cls(
            run_id=data.get("run_id"),
            workflow_id=data.get("workflow_id"),
            nodes=nodes,
            node_order=node_order,
            status=data.get("status", RunStatus.RUNNING),
            inputs=data.get("inputs", {}),
            attempt=data.get("attempt", 0),
            error=data.get("error"),
            created_at=data.get("created_at", 0.0),
            updated_at=data.get("updated_at", 0.0),
            version=version,
            metadata=data.get("metadata", {}),
        )

    @classmethod
    def from_json(cls, payload: str | bytes) -> RunSnapshot:
        try:
            data = json.loads(payload)
        except (TypeError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SnapshotError(f"invalid snapshot JSON: {exc}") from exc
        return cls.from_dict(data)

    @classmethod
    def from_execution(
        cls,
        execution: ExecutionResult,
        *,
        workflow: CompiledWorkflow | None = None,
        inputs: Mapping[str, Any] | None = None,
        created_at: float = 0.0,
        updated_at: float | None = None,
        idempotent_nodes: Mapping[str, bool] | Collection[str] | None = None,
    ) -> RunSnapshot:
        if not isinstance(execution, ExecutionResult):
            raise RecoveryValidationError("execution must be an ExecutionResult")
        node_order = workflow.topological_order if workflow is not None else tuple(execution.node_results)
        nodes: dict[str, NodeSnapshot] = {}
        for node_id in node_order:
            result = execution.node_results.get(node_id)
            if result is None:
                nodes[node_id] = NodeSnapshot(node_id, RecoveryNodeState.PENDING)
                continue
            status_map = {
                NodeStatus.PENDING: RecoveryNodeState.PENDING,
                NodeStatus.RUNNING: RecoveryNodeState.RUNNING,
                NodeStatus.SUCCEEDED: RecoveryNodeState.COMPLETED,
                NodeStatus.FAILED: RecoveryNodeState.FAILED,
                NodeStatus.SKIPPED: RecoveryNodeState.SKIPPED,
                NodeStatus.CANCELLED: RecoveryNodeState.CANCELLED,
            }
            markers = idempotent_nodes
            idempotent = False
            if isinstance(markers, Mapping):
                idempotent = bool(markers.get(node_id, False))
            elif markers is not None:
                idempotent = node_id in markers
            nodes[node_id] = NodeSnapshot(
                node_id=node_id,
                status=status_map[result.status],
                output=result.output,
                attempts=result.attempt,
                error=result.error,
                idempotent=idempotent,
                started_at=result.started_at,
                finished_at=result.finished_at,
            )
        run_status = {
            "succeeded": RunStatus.SUCCEEDED,
            "failed": RunStatus.FAILED,
            "partial_failure": RunStatus.FAILED,
            "cancelled": RunStatus.CANCELLED,
        }[execution.status.value]
        return cls(
            run_id=execution.run_id,
            workflow_id=execution.workflow_id,
            nodes=nodes,
            node_order=node_order,
            status=run_status,
            inputs=dict(inputs or {}),
            attempt=execution.attempt,
            created_at=created_at or execution.started_at,
            updated_at=execution.finished_at if updated_at is None else updated_at,
        )


@dataclass(frozen=True)
class RecoveryPlan:
    run_id: str
    workflow_id: str
    to_execute: tuple[str, ...]
    skipped_nodes: tuple[str, ...]
    blocked_nodes: tuple[str, ...]
    completed_outputs: Mapping[str, Any]
    reasons: Mapping[str, str]

    def __post_init__(self) -> None:
        object.__setattr__(self, "completed_outputs", freeze_value(dict(self.completed_outputs)))
        object.__setattr__(self, "reasons", MappingProxyType(dict(self.reasons)))

    @property
    def pending_nodes(self) -> tuple[str, ...]:
        return self.to_execute

    @property
    def rerun_nodes(self) -> tuple[str, ...]:
        return self.to_execute

    @property
    def has_work(self) -> bool:
        return bool(self.to_execute)

    @property
    def complete(self) -> bool:
        return not self.to_execute and not self.blocked_nodes


def _is_idempotent(
    snapshot: RunSnapshot,
    node_id: str,
    markers: Mapping[str, bool] | Collection[str] | None,
) -> bool:
    if isinstance(markers, Mapping):
        if node_id in markers:
            return bool(markers[node_id])
    elif markers is not None and node_id in markers:
        return True
    node = snapshot.nodes[node_id]
    return node.idempotent or bool(node.metadata.get("idempotent", False))


def plan_recovery(
    snapshot: RunSnapshot | Mapping[str, Any],
    *,
    workflow: CompiledWorkflow | None = None,
    idempotent_nodes: Mapping[str, bool] | Collection[str] | None = None,
    retry_failed: bool = True,
    retry_skipped: bool = True,
) -> RecoveryPlan:
    if isinstance(snapshot, Mapping):
        snapshot = RunSnapshot.from_dict(snapshot)
    if not isinstance(snapshot, RunSnapshot):
        raise RecoveryValidationError("snapshot must be a RunSnapshot or mapping")
    if workflow is not None:
        if workflow.workflow_id != snapshot.workflow_id:
            raise RecoveryValidationError("workflow id does not match snapshot")
        order = workflow.topological_order
        missing = [node_id for node_id in order if node_id not in snapshot.nodes]
        extra = [node_id for node_id in snapshot.nodes if node_id not in workflow.node_map]
        if missing or extra:
            raise RecoveryValidationError(f"snapshot/workflow node mismatch: missing={missing}, extra={extra}")
    else:
        order = snapshot.node_order
    to_execute: list[str] = []
    skipped: list[str] = []
    blocked: list[str] = []
    reasons: dict[str, str] = {}
    completed_outputs: dict[str, Any] = {}
    for node_id in order:
        node = snapshot.nodes[node_id]
        if node.status is RecoveryNodeState.COMPLETED:
            skipped.append(node_id)
            completed_outputs[node_id] = thaw_value(node.output)
            reasons[node_id] = "already_completed"
        elif node.status is RecoveryNodeState.RUNNING:
            if _is_idempotent(snapshot, node_id, idempotent_nodes):
                to_execute.append(node_id)
                reasons[node_id] = "rerun_running_idempotent"
            else:
                blocked.append(node_id)
                reasons[node_id] = "running_node_not_idempotent"
        elif node.status is RecoveryNodeState.FAILED:
            if retry_failed:
                to_execute.append(node_id)
                reasons[node_id] = "retry_failed"
            else:
                blocked.append(node_id)
                reasons[node_id] = "failed_retry_disabled"
        elif node.status is RecoveryNodeState.SKIPPED:
            if retry_skipped:
                to_execute.append(node_id)
                reasons[node_id] = "retry_skipped"
            else:
                blocked.append(node_id)
                reasons[node_id] = "skipped_retry_disabled"
        elif node.status is RecoveryNodeState.CANCELLED:
            if snapshot.status is RunStatus.CANCELLED:
                blocked.append(node_id)
                reasons[node_id] = "run_cancelled"
            else:
                to_execute.append(node_id)
                reasons[node_id] = "retry_cancelled_node"
        else:
            to_execute.append(node_id)
            reasons[node_id] = "pending"
    return RecoveryPlan(
        run_id=snapshot.run_id,
        workflow_id=snapshot.workflow_id,
        to_execute=tuple(to_execute),
        skipped_nodes=tuple(skipped),
        blocked_nodes=tuple(blocked),
        completed_outputs=completed_outputs,
        reasons=reasons,
    )


def recover_execution(
    snapshot: RunSnapshot | Mapping[str, Any],
    workflow: CompiledWorkflow,
    executor: NodeExecutor,
    *,
    idempotent_nodes: Mapping[str, bool] | Collection[str] | None = None,
    cancellation: Any = None,
    event_callback: Any = None,
    fail_on_blocked: bool = True,
) -> ExecutionResult:
    if not isinstance(executor, NodeExecutor):
        raise TypeError("executor must be a NodeExecutor")
    if isinstance(snapshot, Mapping):
        snapshot = RunSnapshot.from_dict(snapshot)
    plan = plan_recovery(snapshot, workflow=workflow, idempotent_nodes=idempotent_nodes)
    if fail_on_blocked and plan.blocked_nodes:
        raise RecoveryValidationError(f"recovery blocked by non-idempotent nodes: {', '.join(plan.blocked_nodes)}")
    return executor.execute(
        workflow,
        run_id=snapshot.run_id,
        inputs=snapshot.inputs,
        attempt=snapshot.attempt + 1,
        cancellation=cancellation,
        event_callback=event_callback,
        completed_outputs=plan.completed_outputs,
        completed_nodes=plan.skipped_nodes,
        skip_nodes={node_id: "blocked_recovery" for node_id in plan.blocked_nodes},
    )


def serialize_snapshot(snapshot: RunSnapshot, *, indent: int | None = None) -> str:
    if not isinstance(snapshot, RunSnapshot):
        raise SnapshotError("snapshot must be a RunSnapshot")
    return snapshot.to_json(indent=indent)


def deserialize_snapshot(payload: str | bytes | Mapping[str, Any]) -> RunSnapshot:
    if isinstance(payload, Mapping):
        return RunSnapshot.from_dict(payload)
    if isinstance(payload, (str, bytes, bytearray)):
        return RunSnapshot.from_json(bytes(payload) if isinstance(payload, bytearray) else payload)
    raise SnapshotError("snapshot payload must be JSON text or a mapping")


load_snapshot = deserialize_snapshot
dump_snapshot = serialize_snapshot
