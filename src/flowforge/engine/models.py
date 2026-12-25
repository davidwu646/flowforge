"""Run records, execution results, and structured error snapshots."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from math import isfinite
from types import MappingProxyType
from typing import Any

from ..domain.enums import NodeType, RunStatus
from ..domain.errors import FlowForgeError, SerializationError
from .errors import InvalidRunIdError

RUN_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")

_ERROR_FIELDS = frozenset(
    {"code", "error_type", "message", "details", "node_id", "attempt"}
)
_NODE_RUN_FIELDS = frozenset(
    {
        "node_id",
        "node_type",
        "idempotency_key",
        "status",
        "attempts",
        "started_at",
        "finished_at",
        "duration",
        "inputs",
        "output",
        "error",
        "skip_reason",
    }
)
_RUN_FIELDS = frozenset(
    {
        "run_id",
        "workflow_id",
        "workflow_version",
        "status",
        "started_at",
        "finished_at",
        "duration",
        "inputs",
        "error",
        "node_runs",
    }
)


def _empty_mapping() -> Mapping[str, Any]:
    return MappingProxyType({})


def validate_run_id(run_id: object) -> str:
    """Validate a caller-supplied run ID and return it unchanged."""

    if not isinstance(run_id, str) or RUN_ID_PATTERN.fullmatch(run_id) is None:
        raise InvalidRunIdError(run_id, pattern=RUN_ID_PATTERN.pattern)
    return run_id


def make_idempotency_key(workflow_id: str, run_id: str, node_id: str) -> str:
    """Build a stable node execution key.

    The key is ``workflow_id:run_id:node_id`` and intentionally excludes the
    attempt number so retries of the same node share one idempotency key.
    """

    return f"{workflow_id}:{run_id}:{node_id}"


def _thaw_json(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _thaw_json(nested) for key, nested in value.items()}
    if isinstance(value, (list, tuple)):
        return [_thaw_json(item) for item in value]
    return value


def _format_timestamp(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _payload_mapping(data: object, *, model: str) -> Mapping[str, Any]:
    if not isinstance(data, Mapping):
        raise SerializationError(f"{model} payload must be a mapping")
    if any(not isinstance(key, str) for key in data):
        raise SerializationError(f"{model} payload contains a non-string key")
    return data


def _reject_unknown(
    payload: Mapping[str, Any],
    allowed: frozenset[str],
    *,
    model: str,
) -> None:
    unknown = sorted(set(payload) - allowed)
    if unknown:
        raise SerializationError(
            f"{model} payload contains unknown field(s): {', '.join(unknown)}",
            field=unknown[0],
        )


def _required_string(payload: Mapping[str, Any], field_name: str, *, model: str) -> str:
    if field_name not in payload:
        raise SerializationError(
            f"Missing required field {field_name!r} for {model}",
            field=field_name,
        )
    value = payload[field_name]
    if not isinstance(value, str):
        raise SerializationError(
            f"{model}.{field_name} must be a string",
            field=field_name,
            value=value,
        )
    return value


def _optional_string(
    payload: Mapping[str, Any],
    field_name: str,
    *,
    model: str,
    default: str | None = None,
) -> str | None:
    if field_name not in payload:
        return default
    value = payload[field_name]
    if value is None and default is None:
        return None
    if not isinstance(value, str):
        raise SerializationError(
            f"{model}.{field_name} must be a string or null",
            field=field_name,
            value=value,
        )
    return value


def _parse_timestamp(value: object, *, field_name: str, model: str) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise SerializationError(
                f"{model}.{field_name} must be an ISO-8601 timestamp",
                field=field_name,
                value=value,
            ) from exc
    else:
        raise SerializationError(
            f"{model}.{field_name} must be an ISO-8601 timestamp or null",
            field=field_name,
            value=value,
        )
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _optional_int(
    payload: Mapping[str, Any],
    field_name: str,
    *,
    model: str,
    default: int | None = None,
) -> int | None:
    if field_name not in payload:
        return default
    value = payload[field_name]
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise SerializationError(
            f"{model}.{field_name} must be an integer or null",
            field=field_name,
            value=value,
        )
    return value


def _duration(payload: Mapping[str, Any], *, model: str) -> float:
    value = payload.get("duration", 0.0)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SerializationError(
            f"{model}.duration must be a finite number",
            field="duration",
            value=value,
        )
    result = float(value)
    if not isfinite(result) or result < 0:
        raise SerializationError(
            f"{model}.duration must be a non-negative finite number",
            field="duration",
            value=value,
        )
    return result


@dataclass(frozen=True, slots=True)
class ErrorRecord:
    """JSON-compatible, structured snapshot of a node or run failure."""

    code: str
    error_type: str
    message: str
    details: Mapping[str, Any] = field(default_factory=_empty_mapping)
    node_id: str | None = None
    attempt: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.details, Mapping):
            raise ValueError("ErrorRecord.details must be a mapping")
        object.__setattr__(self, "details", MappingProxyType(dict(self.details)))

    @classmethod
    def from_exception(
        cls,
        error: BaseException,
        *,
        node_id: str | None = None,
        attempt: int | None = None,
    ) -> ErrorRecord:
        """Capture an exception as a structured record."""

        if isinstance(error, FlowForgeError):
            code = error.code
            message = error.message
            details: Mapping[str, Any] = dict(error.details)
        else:
            code = "NODE_EXECUTION_ERROR"
            message = str(error) or type(error).__name__
            details = {}
        return cls(
            code=code,
            error_type=type(error).__name__,
            message=message,
            details=details,
            node_id=node_id,
            attempt=attempt,
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize the error to JSON-compatible primitives."""

        return {
            "code": self.code,
            "error_type": self.error_type,
            "message": self.message,
            "details": _thaw_json(self.details),
            "node_id": self.node_id,
            "attempt": self.attempt,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ErrorRecord:
        """Deserialize an error record produced by :meth:`to_dict`."""

        payload = _payload_mapping(data, model="ErrorRecord")
        _reject_unknown(payload, _ERROR_FIELDS, model="ErrorRecord")
        details = payload.get("details", {})
        if not isinstance(details, Mapping):
            raise SerializationError(
                "ErrorRecord.details must be a mapping",
                field="details",
                value=details,
            )
        attempt = _optional_int(payload, "attempt", model="ErrorRecord")
        if attempt is not None and attempt < 0:
            raise SerializationError(
                "ErrorRecord.attempt must be non-negative",
                field="attempt",
                value=attempt,
            )
        return cls(
            code=_required_string(payload, "code", model="ErrorRecord"),
            error_type=_required_string(payload, "error_type", model="ErrorRecord"),
            message=_required_string(payload, "message", model="ErrorRecord"),
            details=_thaw_json(details),
            node_id=_optional_string(payload, "node_id", model="ErrorRecord"),
            attempt=attempt,
        )


@dataclass(frozen=True, slots=True)
class NodeResult:
    """Explicit result returned by a node handler."""

    output: Any = None
    skipped: bool = False
    skip_reason: str | None = None

    @classmethod
    def completed(cls, output: Any = None) -> NodeResult:
        """Return a successful result carrying an optional output value."""

        return cls(output=output)

    @classmethod
    def skip(cls, reason: str = "") -> NodeResult:
        """Return a skip result with an optional human-readable reason."""

        return cls(skipped=True, skip_reason=reason)


@dataclass(slots=True)
class NodeRun:
    """Mutable execution record for one workflow node."""

    node_id: str
    node_type: NodeType | str
    idempotency_key: str
    status: RunStatus = RunStatus.PENDING
    attempts: int = 0
    started_at: datetime | None = None
    finished_at: datetime | None = None
    duration: float = 0.0
    inputs: dict[str, Any] = field(default_factory=dict)
    output: Any = None
    error: ErrorRecord | None = None
    skip_reason: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "node_type", NodeType(self.node_type))
        object.__setattr__(self, "status", RunStatus(self.status))

    def to_dict(self) -> dict[str, Any]:
        """Serialize the node run to JSON-compatible primitives."""

        return {
            "node_id": self.node_id,
            "node_type": self.node_type.value,
            "idempotency_key": self.idempotency_key,
            "status": self.status.value,
            "attempts": self.attempts,
            "started_at": _format_timestamp(self.started_at),
            "finished_at": _format_timestamp(self.finished_at),
            "duration": self.duration,
            "inputs": _thaw_json(self.inputs),
            "output": _thaw_json(self.output),
            "error": self.error.to_dict() if self.error is not None else None,
            "skip_reason": self.skip_reason,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> NodeRun:
        """Deserialize a node run produced by :meth:`to_dict`."""

        payload = _payload_mapping(data, model="NodeRun")
        _reject_unknown(payload, _NODE_RUN_FIELDS, model="NodeRun")
        attempts = _optional_int(payload, "attempts", model="NodeRun", default=0)
        if attempts is None or attempts < 0:
            raise SerializationError(
                "NodeRun.attempts must be a non-negative integer",
                field="attempts",
                value=attempts,
            )
        inputs = payload.get("inputs", {})
        if not isinstance(inputs, Mapping):
            raise SerializationError(
                "NodeRun.inputs must be a mapping",
                field="inputs",
                value=inputs,
            )
        raw_error = payload.get("error")
        if raw_error is not None and not isinstance(raw_error, Mapping):
            raise SerializationError(
                "NodeRun.error must be a mapping or null",
                field="error",
                value=raw_error,
            )
        raw_status = payload.get("status", RunStatus.PENDING.value)
        raw_node_type = payload.get("node_type")
        if raw_node_type is None:
            raise SerializationError(
                "Missing required field 'node_type' for NodeRun",
                field="node_type",
            )
        try:
            status = RunStatus(raw_status)
        except (TypeError, ValueError) as exc:
            raise SerializationError(
                "NodeRun.status is invalid",
                field="status",
                value=raw_status,
            ) from exc
        try:
            node_type = NodeType(raw_node_type)
        except (TypeError, ValueError) as exc:
            raise SerializationError(
                "NodeRun.node_type is invalid",
                field="node_type",
                value=raw_node_type,
            ) from exc
        return cls(
            node_id=_required_string(payload, "node_id", model="NodeRun"),
            node_type=node_type,
            idempotency_key=_required_string(
                payload,
                "idempotency_key",
                model="NodeRun",
            ),
            status=status,
            attempts=attempts,
            started_at=_parse_timestamp(
                payload.get("started_at"),
                field_name="started_at",
                model="NodeRun",
            ),
            finished_at=_parse_timestamp(
                payload.get("finished_at"),
                field_name="finished_at",
                model="NodeRun",
            ),
            duration=_duration(payload, model="NodeRun"),
            inputs=_thaw_json(inputs),
            output=_thaw_json(payload.get("output")),
            error=ErrorRecord.from_dict(raw_error) if raw_error is not None else None,
            skip_reason=_optional_string(payload, "skip_reason", model="NodeRun"),
        )


@dataclass(slots=True)
class WorkflowRun:
    """Mutable execution record for one workflow run."""

    run_id: str
    workflow_id: str
    workflow_version: str = ""
    status: RunStatus = RunStatus.PENDING
    started_at: datetime | None = None
    finished_at: datetime | None = None
    duration: float = 0.0
    inputs: dict[str, Any] = field(default_factory=dict)
    node_runs: dict[str, NodeRun] = field(default_factory=dict)
    error: ErrorRecord | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "status", RunStatus(self.status))

    @property
    def outputs(self) -> dict[str, Any]:
        """Return outputs of all nodes that completed successfully."""

        return {
            node_id: node_run.output
            for node_id, node_run in self.node_runs.items()
            if node_run.status == RunStatus.SUCCEEDED
        }

    def to_dict(self) -> dict[str, Any]:
        """Serialize the workflow run to JSON-compatible primitives."""

        return {
            "run_id": self.run_id,
            "workflow_id": self.workflow_id,
            "workflow_version": self.workflow_version,
            "status": self.status.value,
            "started_at": _format_timestamp(self.started_at),
            "finished_at": _format_timestamp(self.finished_at),
            "duration": self.duration,
            "inputs": _thaw_json(self.inputs),
            "error": self.error.to_dict() if self.error is not None else None,
            "node_runs": {
                node_id: node_run.to_dict()
                for node_id, node_run in self.node_runs.items()
            },
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> WorkflowRun:
        """Deserialize a workflow run produced by :meth:`to_dict`."""

        payload = _payload_mapping(data, model="WorkflowRun")
        _reject_unknown(payload, _RUN_FIELDS, model="WorkflowRun")
        inputs = payload.get("inputs", {})
        if not isinstance(inputs, Mapping):
            raise SerializationError(
                "WorkflowRun.inputs must be a mapping",
                field="inputs",
                value=inputs,
            )
        raw_error = payload.get("error")
        if raw_error is not None and not isinstance(raw_error, Mapping):
            raise SerializationError(
                "WorkflowRun.error must be a mapping or null",
                field="error",
                value=raw_error,
            )
        raw_node_runs = payload.get("node_runs", {})
        if not isinstance(raw_node_runs, Mapping):
            raise SerializationError(
                "WorkflowRun.node_runs must be a mapping",
                field="node_runs",
                value=raw_node_runs,
            )
        node_runs: dict[str, NodeRun] = {}
        for node_id, raw_node_run in raw_node_runs.items():
            if not isinstance(node_id, str):
                raise SerializationError(
                    "WorkflowRun.node_runs keys must be strings",
                    field="node_runs",
                )
            if not isinstance(raw_node_run, Mapping):
                raise SerializationError(
                    f"WorkflowRun.node_runs[{node_id!r}] must be a mapping",
                    field=f"node_runs.{node_id}",
                    value=raw_node_run,
                )
            node_runs[node_id] = NodeRun.from_dict(raw_node_run)
        raw_status = payload.get("status", RunStatus.PENDING.value)
        try:
            status = RunStatus(raw_status)
        except (TypeError, ValueError) as exc:
            raise SerializationError(
                "WorkflowRun.status is invalid",
                field="status",
                value=raw_status,
            ) from exc
        return cls(
            run_id=_required_string(payload, "run_id", model="WorkflowRun"),
            workflow_id=_required_string(
                payload,
                "workflow_id",
                model="WorkflowRun",
            ),
            workflow_version=_optional_string(
                payload,
                "workflow_version",
                model="WorkflowRun",
                default="",
            )
            or "",
            status=status,
            started_at=_parse_timestamp(
                payload.get("started_at"),
                field_name="started_at",
                model="WorkflowRun",
            ),
            finished_at=_parse_timestamp(
                payload.get("finished_at"),
                field_name="finished_at",
                model="WorkflowRun",
            ),
            duration=_duration(payload, model="WorkflowRun"),
            inputs=_thaw_json(inputs),
            node_runs=node_runs,
            error=ErrorRecord.from_dict(raw_error) if raw_error is not None else None,
        )
