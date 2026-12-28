"""Execution checkpoints, recovery, and checkpoint store ports."""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import re
import tempfile
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Any, Protocol, runtime_checkable

from ..domain.enums import RunStatus
from ..domain.errors import SerializationError, ValidationError
from ..domain.models import WorkflowDefinition
from .errors import EngineError, InvalidRunIdError
from .models import ErrorRecord, NodeResult, NodeRun, WorkflowRun, validate_run_id

CHECKPOINT_FORMAT: str = "flowforge.checkpoint"
CHECKPOINT_VERSION: int = 1
MAX_CHECKPOINT_BYTES: int = 16 * 1024 * 1024
_CHECKSUM_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_PAYLOAD_FIELDS = frozenset(
    {
        "format",
        "version",
        "run_id",
        "workflow_id",
        "workflow_version",
        "phase",
        "sequence",
        "created_at",
        "workflow_snapshot",
        "context_snapshot",
        "run",
    }
)


class CheckpointError(EngineError):
    """Base class for checkpoint persistence and recovery failures."""

    code = "CHECKPOINT_ERROR"


class CheckpointValidationError(ValidationError, CheckpointError):
    """Raised when checkpoint input or configuration is invalid."""

    code = "CHECKPOINT_VALIDATION_ERROR"


class CheckpointNotFoundError(CheckpointError):
    """Raised when no checkpoint exists for the requested run."""

    code = "CHECKPOINT_NOT_FOUND"

    def __init__(self, run_id: str) -> None:
        self.run_id = run_id
        super().__init__(
            f"Checkpoint {run_id!r} was not found",
            details={"run_id": run_id},
        )


class CheckpointIntegrityError(CheckpointError):
    """Raised when a checkpoint is corrupt, tampered, or structurally invalid."""

    code = "CHECKPOINT_INTEGRITY_ERROR"

    def __init__(self, *, reason: str, run_id: str | None = None) -> None:
        self.reason = reason
        details: dict[str, Any] = {"reason": reason}
        if run_id is not None:
            details["run_id"] = run_id
        super().__init__(
            f"Checkpoint integrity check failed: {reason}",
            details=details,
        )


class CheckpointWorkflowMismatchError(CheckpointIntegrityError):
    """Raised when a checkpoint does not match the workflow being resumed."""

    code = "CHECKPOINT_WORKFLOW_MISMATCH"

    def __init__(
        self,
        run_id: str,
        *,
        reason: str,
        expected: str,
        actual: str,
    ) -> None:
        self.run_id = run_id
        self.expected = expected
        self.actual = actual
        CheckpointError.__init__(
            self,
            "Checkpoint does not match the workflow being resumed",
            details={
                "reason": reason,
                "run_id": run_id,
                "expected": expected,
                "actual": actual,
            },
        )


class CheckpointStoreError(CheckpointError):
    """Raised when a checkpoint store operation fails.

    Only the operation name and exception type are retained because underlying
    filesystem or database errors may contain sensitive paths or credentials.
    """

    code = "CHECKPOINT_STORE_ERROR"

    def __init__(self, operation: str, *, error_type: str) -> None:
        self.operation = operation
        self.error_type = error_type
        super().__init__(
            f"Checkpoint store operation {operation!r} failed ({error_type})",
            details={"operation": operation, "error_type": error_type},
        )


class CheckpointPhase(StrEnum):
    """Point in a run lifecycle at which a checkpoint was written."""

    STARTED = "started"
    NODE_COMPLETED = "node_completed"
    COMPLETED = "completed"


def _format_timestamp(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _parse_timestamp(value: object) -> datetime:
    if not isinstance(value, str):
        raise CheckpointIntegrityError(reason="invalid_created_at")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise CheckpointIntegrityError(reason="invalid_created_at") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _normalize_json(value: Any, *, field: str) -> Any:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise CheckpointValidationError(
                f"Checkpoint {field} contains a non-finite number",
                details={"field": field},
            )
        return value
    if isinstance(value, Mapping):
        normalized: dict[str, Any] = {}
        for key, nested in value.items():
            if not isinstance(key, str):
                raise CheckpointValidationError(
                    f"Checkpoint {field} keys must be strings",
                    details={"field": field},
                )
            normalized[key] = _normalize_json(nested, field=field)
        return normalized
    if isinstance(value, (list, tuple)):
        return [_normalize_json(item, field=field) for item in value]
    raise CheckpointValidationError(
        f"Checkpoint {field} must be JSON-compatible",
        details={"field": field, "value_type": type(value).__name__},
    )


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _checksum_payload(payload: Mapping[str, Any]) -> str:
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _validate_run_id(value: object) -> str:
    try:
        return validate_run_id(value)
    except InvalidRunIdError as exc:
        raise CheckpointValidationError(
            "Checkpoint run_id is invalid",
            details={"field": "run_id", "value_type": type(value).__name__},
        ) from exc


def _validate_workflow_snapshot(value: object) -> dict[str, Any]:
    if not isinstance(value, Mapping) or set(value) != {"id", "version", "node_ids"}:
        raise CheckpointIntegrityError(reason="invalid_workflow_snapshot")
    workflow_id = value.get("id")
    version = value.get("version")
    node_ids = value.get("node_ids")
    if (
        not isinstance(workflow_id, str)
        or not workflow_id
        or not isinstance(version, str)
        or not isinstance(node_ids, Sequence)
        or isinstance(node_ids, (str, bytes))
    ):
        raise CheckpointIntegrityError(reason="invalid_workflow_snapshot")
    normalized_nodes: list[str] = []
    for node_id in node_ids:
        if not isinstance(node_id, str) or not node_id or node_id in normalized_nodes:
            raise CheckpointIntegrityError(reason="invalid_workflow_snapshot")
        normalized_nodes.append(node_id)
    return {"id": workflow_id, "version": version, "node_ids": normalized_nodes}


def _compose_payload(
    *,
    run_id: str,
    workflow_id: str,
    workflow_version: str,
    phase: CheckpointPhase,
    sequence: int,
    created_at: datetime,
    workflow_snapshot: Mapping[str, Any],
    context_snapshot: Mapping[str, Any],
    run_payload: Mapping[str, Any],
) -> dict[str, Any]:
    return {
        "format": CHECKPOINT_FORMAT,
        "version": CHECKPOINT_VERSION,
        "run_id": run_id,
        "workflow_id": workflow_id,
        "workflow_version": workflow_version,
        "phase": phase.value,
        "sequence": sequence,
        "created_at": _format_timestamp(created_at),
        "workflow_snapshot": {
            "id": workflow_id,
            "version": workflow_version,
            "node_ids": list(workflow_snapshot["node_ids"]),
        },
        "context_snapshot": dict(context_snapshot),
        "run": dict(run_payload),
    }


def _build_context_snapshot(run: WorkflowRun) -> dict[str, Any]:
    run_payload = run.to_dict()
    node_runs = run_payload.get("node_runs", {})
    node_outputs: dict[str, Any] = {}
    completed_node_ids: list[str] = []
    for node_id, node_payload in node_runs.items():
        status = node_payload.get("status")
        if status == RunStatus.SUCCEEDED.value:
            node_outputs[node_id] = node_payload.get("output")
        if status in (RunStatus.SUCCEEDED.value, RunStatus.SKIPPED.value):
            completed_node_ids.append(node_id)
    return {
        "inputs": run_payload.get("inputs", {}),
        "node_outputs": node_outputs,
        "completed_node_ids": completed_node_ids,
    }


@dataclass(frozen=True, slots=True)
class Checkpoint:
    """Immutable, checksummed snapshot of an in-progress or completed run."""

    run_id: str
    workflow_id: str
    workflow_version: str
    phase: CheckpointPhase
    sequence: int
    created_at: datetime
    workflow_snapshot: Mapping[str, Any]
    context_snapshot: Mapping[str, Any]
    run: WorkflowRun
    checksum: str

    def __post_init__(self) -> None:
        run_id = _validate_run_id(self.run_id)
        if not isinstance(self.run, WorkflowRun):
            raise CheckpointValidationError(
                "Checkpoint.run must be a WorkflowRun",
                details={"field": "run"},
            )
        if self.run.run_id != run_id:
            raise CheckpointValidationError(
                "Checkpoint.run_id must match run.run_id",
                details={"field": "run_id"},
            )
        if not isinstance(self.workflow_id, str) or not self.workflow_id:
            raise CheckpointValidationError(
                "Checkpoint.workflow_id must be a non-empty string",
                details={"field": "workflow_id"},
            )
        if not isinstance(self.workflow_version, str):
            raise CheckpointValidationError(
                "Checkpoint.workflow_version must be a string",
                details={"field": "workflow_version"},
            )
        if self.run.workflow_id != self.workflow_id:
            raise CheckpointValidationError(
                "Checkpoint.workflow_id must match run.workflow_id",
                details={"field": "workflow_id"},
            )
        try:
            phase = CheckpointPhase(self.phase)
        except (TypeError, ValueError) as exc:
            raise CheckpointValidationError(
                "Checkpoint.phase is invalid",
                details={"field": "phase"},
            ) from exc
        if (
            isinstance(self.sequence, bool)
            or not isinstance(self.sequence, int)
            or self.sequence < 1
        ):
            raise CheckpointValidationError(
                "Checkpoint.sequence must be a positive integer",
                details={"field": "sequence"},
            )
        if not isinstance(self.created_at, datetime):
            raise CheckpointValidationError(
                "Checkpoint.created_at must be a datetime",
                details={"field": "created_at"},
            )
        created_at = self.created_at
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        created_at = created_at.astimezone(timezone.utc)
        try:
            workflow_snapshot = _validate_workflow_snapshot(self.workflow_snapshot)
        except CheckpointIntegrityError as exc:
            raise CheckpointValidationError(
                "Checkpoint.workflow_snapshot is invalid",
                details={"field": "workflow_snapshot"},
            ) from exc
        if (
            workflow_snapshot["id"] != self.workflow_id
            or workflow_snapshot["version"] != self.workflow_version
        ):
            raise CheckpointValidationError(
                "Checkpoint.workflow_snapshot does not match workflow metadata",
                details={"field": "workflow_snapshot"},
            )
        normalized_context = _normalize_json(
            self.context_snapshot,
            field="context_snapshot",
        )
        if not isinstance(normalized_context, dict):
            raise CheckpointValidationError(
                "Checkpoint.context_snapshot must be a mapping",
                details={"field": "context_snapshot"},
            )
        try:
            run = WorkflowRun.from_dict(self.run.to_dict())
            run_payload = run.to_dict()
        except (SerializationError, ValueError) as exc:
            raise CheckpointValidationError(
                "Checkpoint.run is not serializable",
                details={"field": "run"},
            ) from exc
        if self.run.workflow_id != self.workflow_id:
            raise CheckpointValidationError(
                "Checkpoint.workflow_id does not match run",
                details={"field": "workflow_id"},
            )
        known_nodes = set(workflow_snapshot["node_ids"])
        if set(run.node_runs) - known_nodes:
            raise CheckpointValidationError(
                "Checkpoint.run contains unknown node runs",
                details={"field": "run"},
            )
        if not isinstance(self.checksum, str) or _CHECKSUM_PATTERN.fullmatch(
            self.checksum
        ) is None:
            raise CheckpointValidationError(
                "Checkpoint.checksum must be a SHA-256 hex digest",
                details={"field": "checksum"},
            )
        payload = _compose_payload(
            run_id=run_id,
            workflow_id=self.workflow_id,
            workflow_version=self.workflow_version,
            phase=phase,
            sequence=self.sequence,
            created_at=created_at,
            workflow_snapshot=workflow_snapshot,
            context_snapshot=normalized_context,
            run_payload=run_payload,
        )
        if _checksum_payload(payload) != self.checksum:
            raise CheckpointValidationError(
                "Checkpoint.checksum does not match payload",
                details={"field": "checksum"},
            )
        object.__setattr__(self, "run_id", run_id)
        object.__setattr__(self, "phase", phase)
        object.__setattr__(self, "created_at", created_at)
        object.__setattr__(
            self,
            "workflow_snapshot",
            MappingProxyType(
                {
                    "id": workflow_snapshot["id"],
                    "version": workflow_snapshot["version"],
                    "node_ids": tuple(workflow_snapshot["node_ids"]),
                }
            ),
        )
        object.__setattr__(self, "context_snapshot", MappingProxyType(normalized_context))
        object.__setattr__(self, "run", run)

    @property
    def completed_node_ids(self) -> tuple[str, ...]:
        """Return completed node IDs in deterministic order."""

        return tuple(
            node_id
            for node_id, node_run in self.run.node_runs.items()
            if node_run.status in (RunStatus.SUCCEEDED, RunStatus.SKIPPED)
        )

    def to_payload(self) -> dict[str, Any]:
        """Serialize the checkpoint without its checksum field."""

        return _compose_payload(
            run_id=self.run_id,
            workflow_id=self.workflow_id,
            workflow_version=self.workflow_version,
            phase=self.phase,
            sequence=self.sequence,
            created_at=self.created_at,
            workflow_snapshot=self.workflow_snapshot,
            context_snapshot=self.context_snapshot,
            run_payload=self.run.to_dict(),
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize the checkpoint to a checksum-enveloped dictionary."""

        return {"checksum": self.checksum, "payload": self.to_payload()}

    @classmethod
    def from_workflow(
        cls,
        workflow: WorkflowDefinition,
        run: WorkflowRun,
        *,
        phase: CheckpointPhase,
        sequence: int,
        created_at: datetime,
        context_snapshot: Mapping[str, Any] | None = None,
    ) -> Checkpoint:
        """Build a checkpoint and compute its SHA-256 checksum."""

        if not isinstance(workflow, WorkflowDefinition):
            raise CheckpointValidationError(
                "Checkpoint workflow must be a WorkflowDefinition",
                details={"value_type": type(workflow).__name__},
            )
        if not isinstance(run, WorkflowRun):
            raise CheckpointValidationError(
                "Checkpoint run must be a WorkflowRun",
                details={"value_type": type(run).__name__},
            )
        if not isinstance(phase, CheckpointPhase):
            try:
                phase = CheckpointPhase(phase)
            except (TypeError, ValueError) as exc:
                raise CheckpointValidationError(
                    "Checkpoint.phase is invalid",
                    details={"field": "phase"},
                ) from exc
        if not isinstance(created_at, datetime):
            raise CheckpointValidationError(
                "Checkpoint.created_at must be a datetime",
                details={"field": "created_at"},
            )
        created_at_utc = (
            created_at.replace(tzinfo=timezone.utc)
            if created_at.tzinfo is None
            else created_at.astimezone(timezone.utc)
        )
        snapshot = {
            "id": workflow.id,
            "version": workflow.version,
            "node_ids": list(workflow.topological_sort()),
        }
        chosen_context = (
            _build_context_snapshot(run) if context_snapshot is None else context_snapshot
        )
        normalized_context = _normalize_json(
            chosen_context,
            field="context_snapshot",
        )
        if not isinstance(normalized_context, dict):
            raise CheckpointValidationError(
                "Checkpoint.context_snapshot must be a mapping",
                details={"field": "context_snapshot"},
            )
        run_payload = _normalize_json(run.to_dict(), field="run")
        if not isinstance(run_payload, dict):
            raise CheckpointValidationError(
                "Checkpoint.run is not serializable",
                details={"field": "run"},
            )
        payload = _compose_payload(
            run_id=run.run_id,
            workflow_id=workflow.id,
            workflow_version=workflow.version,
            phase=phase,
            sequence=sequence,
            created_at=created_at_utc,
            workflow_snapshot=snapshot,
            context_snapshot=normalized_context,
            run_payload=run_payload,
        )
        checksum = _checksum_payload(payload)
        return cls(
            run_id=run.run_id,
            workflow_id=workflow.id,
            workflow_version=workflow.version,
            phase=phase,
            sequence=sequence,
            created_at=created_at_utc,
            workflow_snapshot=snapshot,
            context_snapshot=normalized_context,
            run=run,
            checksum=checksum,
        )

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Checkpoint:
        """Deserialize and verify a checkpoint envelope."""

        if not isinstance(data, Mapping):
            raise CheckpointIntegrityError(reason="not_a_mapping")
        if set(data) != {"checksum", "payload"}:
            raise CheckpointIntegrityError(reason="invalid_envelope")
        checksum = data.get("checksum")
        payload = data.get("payload")
        if not isinstance(checksum, str) or _CHECKSUM_PATTERN.fullmatch(checksum) is None:
            raise CheckpointIntegrityError(reason="invalid_checksum")
        if not isinstance(payload, Mapping):
            raise CheckpointIntegrityError(reason="invalid_payload")
        if set(payload) != _PAYLOAD_FIELDS:
            raise CheckpointIntegrityError(reason="invalid_payload_fields")
        try:
            actual_checksum = _checksum_payload(payload)
        except (TypeError, ValueError) as exc:
            raise CheckpointIntegrityError(reason="unserializable_payload") from exc
        if actual_checksum != checksum:
            raise CheckpointIntegrityError(reason="checksum_mismatch")
        if payload.get("format") != CHECKPOINT_FORMAT:
            raise CheckpointIntegrityError(reason="unsupported_format")
        if payload.get("version") != CHECKPOINT_VERSION:
            raise CheckpointIntegrityError(reason="unsupported_version")
        raw_phase = payload.get("phase")
        try:
            phase = CheckpointPhase(raw_phase)
        except (TypeError, ValueError) as exc:
            raise CheckpointIntegrityError(reason="invalid_phase") from exc
        sequence = payload.get("sequence")
        if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 1:
            raise CheckpointIntegrityError(reason="invalid_sequence")
        created_at = _parse_timestamp(payload.get("created_at"))
        workflow_snapshot = _validate_workflow_snapshot(
            payload.get("workflow_snapshot")
        )
        context_snapshot = payload.get("context_snapshot")
        if not isinstance(context_snapshot, Mapping):
            raise CheckpointIntegrityError(reason="invalid_context_snapshot")
        raw_run = payload.get("run")
        if not isinstance(raw_run, Mapping):
            raise CheckpointIntegrityError(reason="invalid_run")
        try:
            run = WorkflowRun.from_dict(raw_run)
        except (SerializationError, ValidationError, ValueError) as exc:
            raise CheckpointIntegrityError(reason="invalid_run") from exc
        try:
            run_id = _validate_run_id(payload.get("run_id"))
        except CheckpointValidationError as exc:
            raise CheckpointIntegrityError(reason="invalid_run_id") from exc
        workflow_id = payload.get("workflow_id")
        workflow_version = payload.get("workflow_version")
        if (
            not isinstance(workflow_id, str)
            or not workflow_id
            or not isinstance(workflow_version, str)
        ):
            raise CheckpointIntegrityError(reason="invalid_workflow")
        if (
            run.run_id != run_id
            or run.workflow_id != workflow_id
            or workflow_snapshot["id"] != workflow_id
            or workflow_snapshot["version"] != workflow_version
        ):
            raise CheckpointIntegrityError(reason="metadata_mismatch")
        if set(run.node_runs) - set(workflow_snapshot["node_ids"]):
            raise CheckpointIntegrityError(reason="unknown_node_run")
        return cls(
            run_id=run_id,
            workflow_id=workflow_id,
            workflow_version=workflow_version,
            phase=phase,
            sequence=sequence,
            created_at=created_at,
            workflow_snapshot=workflow_snapshot,
            context_snapshot=context_snapshot,
            run=run,
            checksum=checksum,
        )


@runtime_checkable
class CheckpointStore(Protocol):
    """Port for persisting and retrieving execution checkpoints."""

    def save(self, checkpoint: Checkpoint) -> Checkpoint:
        """Persist a checkpoint idempotently and return the stored snapshot."""

    def load(self, run_id: str) -> Checkpoint | None:
        """Load the checkpoint for *run_id*, or ``None`` when absent."""

    def delete(self, run_id: str) -> bool:
        """Delete the checkpoint for *run_id* and return whether one existed."""


def _clone_checkpoint(checkpoint: Checkpoint) -> Checkpoint:
    return Checkpoint.from_dict(checkpoint.to_dict())


class InMemoryCheckpointStore:
    """Thread-safe in-memory checkpoint store with optimistic sequence guards."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._checkpoints: dict[str, Checkpoint] = {}

    def save(self, checkpoint: Checkpoint) -> Checkpoint:
        if not isinstance(checkpoint, Checkpoint):
            raise CheckpointValidationError(
                "Checkpoint store expects a Checkpoint",
                details={"value_type": type(checkpoint).__name__},
            )
        validated = _clone_checkpoint(checkpoint)
        with self._lock:
            existing = self._checkpoints.get(validated.run_id)
            if existing is not None:
                if existing.sequence == validated.sequence:
                    if existing.checksum != validated.checksum:
                        raise CheckpointStoreError(
                            "save",
                            error_type="CheckpointConflict",
                        )
                    return _clone_checkpoint(existing)
                if existing.sequence > validated.sequence:
                    raise CheckpointStoreError(
                        "save",
                        error_type="StaleCheckpointSequence",
                    )
            self._checkpoints[validated.run_id] = validated
            return _clone_checkpoint(validated)

    def load(self, run_id: str) -> Checkpoint | None:
        normalized = _validate_run_id(run_id)
        with self._lock:
            checkpoint = self._checkpoints.get(normalized)
            return None if checkpoint is None else _clone_checkpoint(checkpoint)

    def delete(self, run_id: str) -> bool:
        normalized = _validate_run_id(run_id)
        with self._lock:
            return self._checkpoints.pop(normalized, None) is not None

    def __len__(self) -> int:
        with self._lock:
            return len(self._checkpoints)


class FileCheckpointStore:
    """Checkpoint store using atomic JSON files under a root directory."""

    def __init__(self, root: str | os.PathLike[str]) -> None:
        if not isinstance(root, (str, os.PathLike)):
            raise CheckpointValidationError(
                "FileCheckpointStore.root must be a path",
                details={"field": "root", "value_type": type(root).__name__},
            )
        path = Path(root)
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise CheckpointStoreError(
                "initialize",
                error_type=type(exc).__name__,
            ) from None
        if not path.is_dir():
            raise CheckpointValidationError(
                "FileCheckpointStore.root must be a directory",
                details={"field": "root"},
            )
        self._root = path
        self._lock = threading.RLock()

    @property
    def root(self) -> Path:
        return self._root

    def _path_for(self, run_id: str) -> Path:
        return self._root / f"{_validate_run_id(run_id)}.json"

    def save(self, checkpoint: Checkpoint) -> Checkpoint:
        if not isinstance(checkpoint, Checkpoint):
            raise CheckpointValidationError(
                "Checkpoint store expects a Checkpoint",
                details={"value_type": type(checkpoint).__name__},
            )
        validated = _clone_checkpoint(checkpoint)
        target = self._path_for(validated.run_id)
        with self._lock:
            existing = self._read_existing(target, run_id=validated.run_id)
            if existing is not None:
                if existing.sequence == validated.sequence:
                    if existing.checksum != validated.checksum:
                        raise CheckpointStoreError(
                            "save",
                            error_type="CheckpointConflict",
                        )
                    return _clone_checkpoint(existing)
                if existing.sequence > validated.sequence:
                    raise CheckpointStoreError(
                        "save",
                        error_type="StaleCheckpointSequence",
                    )
            self._atomic_write(target, validated.to_dict())
        return _clone_checkpoint(validated)

    def load(self, run_id: str) -> Checkpoint | None:
        target = self._path_for(run_id)
        with self._lock:
            return self._read_existing(target, run_id=run_id)

    def delete(self, run_id: str) -> bool:
        target = self._path_for(run_id)
        with self._lock:
            try:
                target.unlink()
            except FileNotFoundError:
                return False
            except OSError as exc:
                raise CheckpointStoreError(
                    "delete",
                    error_type=type(exc).__name__,
                ) from None
            return True

    def _read_existing(self, target: Path, *, run_id: str) -> Checkpoint | None:
        try:
            file_size = target.stat().st_size
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise CheckpointStoreError(
                "load",
                error_type=type(exc).__name__,
            ) from None
        if file_size > MAX_CHECKPOINT_BYTES:
            raise CheckpointIntegrityError(
                reason="checkpoint_too_large",
                run_id=run_id,
            )
        try:
            raw = target.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except UnicodeError as exc:
            raise CheckpointIntegrityError(
                reason="corrupt_encoding",
                run_id=run_id,
            ) from exc
        except OSError as exc:
            raise CheckpointStoreError(
                "load",
                error_type=type(exc).__name__,
            ) from None
        try:
            decoded = json.loads(raw)
        except (json.JSONDecodeError, ValueError) as exc:
            raise CheckpointIntegrityError(
                reason="corrupt_json",
                run_id=run_id,
            ) from exc
        checkpoint = Checkpoint.from_dict(decoded)
        if checkpoint.run_id != run_id:
            raise CheckpointIntegrityError(
                reason="file_run_id_mismatch",
                run_id=run_id,
            )
        return checkpoint

    def _atomic_write(self, target: Path, payload: Mapping[str, Any]) -> None:
        try:
            encoded = _canonical_json(payload).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise CheckpointValidationError(
                "Checkpoint payload is not JSON-compatible",
                details={"field": "payload"},
            ) from exc
        if len(encoded) > MAX_CHECKPOINT_BYTES:
            raise CheckpointValidationError(
                "Checkpoint exceeds the maximum stored size",
                details={"field": "payload"},
            )
        descriptor: int | None = None
        temp_path: Path | None = None
        try:
            descriptor, temp_name = tempfile.mkstemp(
                prefix=f".{target.name}.",
                suffix=".tmp",
                dir=str(self._root),
            )
            temp_path = Path(temp_name)
            with os.fdopen(descriptor, "wb") as handle:
                descriptor = None
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, target)
            temp_path = None
        except OSError as exc:
            raise CheckpointStoreError(
                "save",
                error_type=type(exc).__name__,
            ) from None
        finally:
            if descriptor is not None:
                try:
                    os.close(descriptor)
                except OSError:
                    pass
            if temp_path is not None:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    pass


class _CheckpointHook:
    """Runner hook that persists a checkpoint at lifecycle boundaries."""

    def __init__(
        self,
        workflow: WorkflowDefinition,
        store: CheckpointStore,
        clock: Any,
        *,
        sequence: int = 0,
    ) -> None:
        self._workflow = workflow
        self._store = store
        self._clock = clock
        self._sequence = sequence
        self.last_checkpoint: Checkpoint | None = None

    def on_event(
        self,
        *,
        event: str,
        run: WorkflowRun,
        node_id: str | None = None,
    ) -> Checkpoint | None:
        del node_id
        phases = {
            "run_started": CheckpointPhase.STARTED,
            "node_completed": CheckpointPhase.NODE_COMPLETED,
            "run_finished": CheckpointPhase.COMPLETED,
        }
        phase = phases.get(event)
        if phase is None:
            return None
        if run.workflow_id != self._workflow.id:
            raise CheckpointValidationError(
                "Checkpoint run does not belong to the workflow",
                details={"field": "workflow_id"},
            )
        self._sequence += 1
        checkpoint = Checkpoint.from_workflow(
            self._workflow,
            run,
            phase=phase,
            sequence=self._sequence,
            created_at=self._clock.now(),
            context_snapshot=_build_context_snapshot(run),
        )
        saved = self._store.save(checkpoint)
        self.last_checkpoint = saved
        return saved


def _seed_resumed_run(
    workflow: WorkflowDefinition,
    checkpoint: Checkpoint,
    *,
    run_id: str,
) -> tuple[WorkflowRun, tuple[str, ...], dict[str, Any]]:
    if checkpoint.run_id != run_id:
        raise CheckpointWorkflowMismatchError(
            run_id,
            reason="run_id",
            expected=run_id,
            actual=checkpoint.run_id,
        )
    if checkpoint.workflow_id != workflow.id:
        raise CheckpointWorkflowMismatchError(
            run_id,
            reason="workflow_id",
            expected=workflow.id,
            actual=checkpoint.workflow_id,
        )
    if checkpoint.workflow_version != workflow.version:
        raise CheckpointWorkflowMismatchError(
            run_id,
            reason="workflow_version",
            expected=workflow.version,
            actual=checkpoint.workflow_version,
        )
    order = workflow.topological_sort()
    snapshot_order = tuple(checkpoint.workflow_snapshot.get("node_ids", ()))
    if snapshot_order != order:
        raise CheckpointWorkflowMismatchError(
            run_id,
            reason="node_layout",
            expected=",".join(order),
            actual=",".join(snapshot_order),
        )
    nodes_by_id = {node.id: node for node in workflow.nodes}
    children: dict[str, list[str]] = {node_id: [] for node_id in order}
    for edge in workflow.edges:
        children[edge.source].append(edge.target)
    stored_runs = checkpoint.run.node_runs
    node_runs: dict[str, NodeRun] = {}
    failed_or_running: list[str] = []
    for node_id in order:
        existing = stored_runs.get(node_id)
        if existing is not None and existing.node_type != nodes_by_id[node_id].type:
            raise CheckpointIntegrityError(
                reason="node_type_mismatch",
                run_id=run_id,
            )
        if existing is not None and existing.status in (
            RunStatus.SUCCEEDED,
            RunStatus.SKIPPED,
        ):
            node_runs[node_id] = NodeRun.from_dict(existing.to_dict())
            continue
        if existing is not None and existing.status in (
            RunStatus.FAILED,
            RunStatus.RUNNING,
        ):
            failed_or_running.append(node_id)
        node_runs[node_id] = NodeRun(
            node_id=node_id,
            node_type=nodes_by_id[node_id].type,
            idempotency_key=(
                existing.idempotency_key
                if existing is not None
                else f"{workflow.id}:{run_id}:{node_id}"
            ),
        )
    reset_nodes: set[str] = set()
    queue = list(failed_or_running)
    while queue:
        current = queue.pop(0)
        if current in reset_nodes:
            continue
        reset_nodes.add(current)
        queue.extend(children.get(current, ()))
    for node_id in reset_nodes:
        if node_id in node_runs and node_runs[node_id].status in (
            RunStatus.SUCCEEDED,
            RunStatus.SKIPPED,
        ):
            node_runs[node_id] = NodeRun(
                node_id=node_id,
                node_type=nodes_by_id[node_id].type,
                idempotency_key=node_runs[node_id].idempotency_key,
            )
    completed = tuple(
        node_id
        for node_id in order
        if node_runs[node_id].status in (RunStatus.SUCCEEDED, RunStatus.SKIPPED)
    )
    context_snapshot = dict(checkpoint.context_snapshot)
    snapshot_inputs = context_snapshot.get("inputs")
    restored_inputs = (
        dict(snapshot_inputs)
        if isinstance(snapshot_inputs, Mapping)
        else dict(checkpoint.run.inputs)
    )
    run = WorkflowRun(
        run_id=run_id,
        workflow_id=workflow.id,
        workflow_version=workflow.version,
        status=RunStatus.RUNNING,
        started_at=checkpoint.run.started_at,
        inputs=restored_inputs,
        node_runs=node_runs,
    )
    return run, completed, context_snapshot


def _make_context_factory(
    workflow: WorkflowDefinition,
    context_snapshot: Mapping[str, Any],
) -> Any:
    from .context import ExecutionContext

    restored_outputs = context_snapshot.get("node_outputs")
    baseline_outputs = (
        dict(restored_outputs) if isinstance(restored_outputs, Mapping) else {}
    )

    def factory(
        *,
        run: WorkflowRun,
        node: Any,
        node_run: NodeRun,
    ) -> ExecutionContext:
        node_outputs = dict(baseline_outputs)
        for node_id, node_state in run.node_runs.items():
            if node_state.status == RunStatus.SUCCEEDED:
                node_outputs[node_id] = node_state.output
        parent_ids = sorted(
            edge.source for edge in workflow.edges if edge.target == node.id
        )
        node_inputs = {
            parent_id: node_outputs[parent_id]
            for parent_id in parent_ids
            if parent_id in node_outputs
            and run.node_runs[parent_id].status == RunStatus.SUCCEEDED
        }
        return ExecutionContext(
            run_id=run.run_id,
            workflow=workflow,
            inputs=run.inputs,
            node=node,
            node_inputs=node_inputs,
            node_outputs=node_outputs,
            idempotency_key=node_run.idempotency_key,
        )

    return factory


class CheckpointedWorkflowRunner:
    """Wrapper that checkpoints a workflow run after each completed node.

    ``run()`` delegates to the wrapped runner and records checkpoints at run
    start, after every node completion, and at run completion. ``resume()``
    loads the latest checkpoint, restores the recorded inputs and node output
    context, skips already completed nodes, and continues the remaining DAG.
    """

    def __init__(
        self,
        runner: Any,
        store: CheckpointStore | None = None,
        *,
        clock: Any | None = None,
    ) -> None:
        if not callable(getattr(runner, "run", None)):
            raise CheckpointValidationError(
                "CheckpointedWorkflowRunner.runner must provide run()",
                details={"value_type": type(runner).__name__},
            )
        if store is not None and not isinstance(store, CheckpointStore):
            raise CheckpointValidationError(
                "CheckpointedWorkflowRunner.store must implement CheckpointStore",
                details={"value_type": type(store).__name__},
            )
        if clock is None:
            clock = getattr(runner, "_clock", None)
        if clock is not None and not callable(getattr(clock, "now", None)):
            raise CheckpointValidationError(
                "CheckpointedWorkflowRunner.clock must provide now()",
                details={"value_type": type(clock).__name__},
            )
        self._runner = runner
        self._store: CheckpointStore = (
            store if store is not None else InMemoryCheckpointStore()
        )
        self._clock = clock
        self._last_checkpoint: Checkpoint | None = None

    @property
    def runner(self) -> Any:
        return self._runner

    @property
    def store(self) -> CheckpointStore:
        return self._store

    @property
    def last_checkpoint(self) -> Checkpoint | None:
        return self._last_checkpoint

    def run(
        self,
        workflow: WorkflowDefinition,
        inputs: Mapping[str, Any] | None = None,
        *,
        run_id: str | None = None,
    ) -> WorkflowRun:
        """Run a workflow and persist checkpoints at each lifecycle boundary."""

        self._validate_workflow(workflow)
        hook = _CheckpointHook(
            workflow,
            self._store,
            self._resolve_clock(),
        )
        try:
            if self._supports_checkpoint_hook():
                result = self._runner.run(
                    workflow,
                    inputs,
                    run_id=run_id,
                    checkpoint_hook=hook,
                )
            else:
                result = self._runner.run(workflow, inputs, run_id=run_id)
                hook.on_event(event="run_finished", run=result)
            if hook.last_checkpoint is None or (
                hook.last_checkpoint.phase is not CheckpointPhase.COMPLETED
            ):
                hook.on_event(event="run_finished", run=result)
            return result
        finally:
            if hook.last_checkpoint is not None:
                self._last_checkpoint = hook.last_checkpoint

    def resume(
        self,
        workflow: WorkflowDefinition,
        *,
        run_id: str | None = None,
    ) -> WorkflowRun:
        """Resume the latest checkpoint for *run_id*."""

        self._validate_workflow(workflow)
        if run_id is None:
            raise CheckpointValidationError(
                "resume() requires run_id to select a checkpoint",
                details={"field": "run_id"},
            )
        selected_run_id = _validate_run_id(run_id)
        checkpoint = self._store.load(selected_run_id)
        if checkpoint is None:
            raise CheckpointNotFoundError(selected_run_id)
        resumed_run, completed, context_snapshot = _seed_resumed_run(
            workflow,
            checkpoint,
            run_id=selected_run_id,
        )
        if (
            checkpoint.phase is CheckpointPhase.COMPLETED
            and len(completed) == len(resumed_run.node_runs)
            and checkpoint.run.status in (RunStatus.SUCCEEDED, RunStatus.SKIPPED)
        ):
            self._last_checkpoint = checkpoint
            return WorkflowRun.from_dict(checkpoint.run.to_dict())
        hook = _CheckpointHook(
            workflow,
            self._store,
            self._resolve_clock(),
            sequence=checkpoint.sequence,
        )
        hook.last_checkpoint = checkpoint
        context_factory = _make_context_factory(workflow, context_snapshot)
        try:
            resume_hook = getattr(self._runner, "_resume_from_checkpoint", None)
            if callable(resume_hook):
                result = resume_hook(
                    workflow,
                    resumed_run,
                    context_factory,
                    checkpoint_hook=hook,
                    restored_sequence=checkpoint.sequence,
                )
            else:
                result = self._resume_fallback(
                    workflow,
                    resumed_run,
                    context_factory,
                    hook,
                    completed,
                )
            if hook.last_checkpoint is None or (
                hook.last_checkpoint.phase is not CheckpointPhase.COMPLETED
            ):
                hook.on_event(event="run_finished", run=result)
            return result
        finally:
            if hook.last_checkpoint is not None:
                self._last_checkpoint = hook.last_checkpoint

    def _resume_fallback(
        self,
        workflow: WorkflowDefinition,
        resumed_run: WorkflowRun,
        context_factory: Any,
        hook: _CheckpointHook,
        completed: Sequence[str],
    ) -> WorkflowRun:
        from .handlers import HandlerRegistry

        registry = getattr(self._runner, "registry", None)
        if not isinstance(registry, HandlerRegistry):
            raise CheckpointValidationError(
                "Resuming a custom runner requires a HandlerRegistry",
                details={"value_type": type(self._runner).__name__},
            )
        nodes_by_id = {node.id: node for node in workflow.nodes}
        order = workflow.topological_sort()
        parents: dict[str, list[str]] = {node_id: [] for node_id in order}
        for edge in workflow.edges:
            parents[edge.target].append(edge.source)
        for parent_ids in parents.values():
            parent_ids.sort()
        done = set(completed)
        hook.on_event(event="run_started", run=resumed_run)
        for node_id in order:
            if node_id in done:
                continue
            node = nodes_by_id[node_id]
            node_run = resumed_run.node_runs[node_id]
            parent_runs = [
                resumed_run.node_runs[parent_id] for parent_id in parents[node_id]
            ]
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
            node_run.attempts += 1
            if skip_reason is not None:
                node_run.status = RunStatus.SKIPPED
                node_run.skip_reason = skip_reason
                hook.on_event(event="node_completed", run=resumed_run, node_id=node_id)
                continue
            handler = registry.get_for_node(node)
            context = context_factory(
                run=resumed_run,
                node=node,
                node_run=node_run,
            )
            try:
                raw_result = handler(context)
                normalized = (
                    raw_result
                    if isinstance(raw_result, NodeResult)
                    else NodeResult.completed(raw_result)
                )
            except Exception as exc:
                node_run.status = RunStatus.FAILED
                node_run.error = ErrorRecord.from_exception(
                    exc,
                    node_id=node_id,
                    attempt=node_run.attempts,
                )
                hook.on_event(event="node_completed", run=resumed_run, node_id=node_id)
                continue
            if normalized.skipped:
                node_run.status = RunStatus.SKIPPED
                node_run.skip_reason = normalized.skip_reason
            else:
                node_run.status = RunStatus.SUCCEEDED
                node_run.output = normalized.output
            hook.on_event(event="node_completed", run=resumed_run, node_id=node_id)
        failed_node = next(
            (
                item
                for item in resumed_run.node_runs.values()
                if item.status == RunStatus.FAILED
            ),
            None,
        )
        if failed_node is not None:
            resumed_run.status = RunStatus.FAILED
            resumed_run.error = failed_node.error
        elif resumed_run.node_runs and all(
            item.status == RunStatus.SKIPPED
            for item in resumed_run.node_runs.values()
        ):
            resumed_run.status = RunStatus.SKIPPED
        else:
            resumed_run.status = RunStatus.SUCCEEDED
        resumed_run.finished_at = self._resolve_clock().now()
        hook.on_event(event="run_finished", run=resumed_run)
        return resumed_run

    def _supports_checkpoint_hook(self) -> bool:
        try:
            parameters = inspect.signature(self._runner.run).parameters
        except (TypeError, ValueError):
            return False
        return "checkpoint_hook" in parameters or any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in parameters.values()
        )

    @staticmethod
    def _validate_workflow(workflow: WorkflowDefinition) -> None:
        if not isinstance(workflow, WorkflowDefinition):
            raise CheckpointValidationError(
                "Workflow must be a WorkflowDefinition",
                details={"value_type": type(workflow).__name__},
            )

    def _resolve_clock(self) -> Any:
        if self._clock is not None:
            return self._clock

        class _SystemCheckpointClock:
            @staticmethod
            def now() -> datetime:
                return datetime.now(timezone.utc)

        return _SystemCheckpointClock()


__all__ = [
    "CHECKPOINT_FORMAT",
    "CHECKPOINT_VERSION",
    "MAX_CHECKPOINT_BYTES",
    "Checkpoint",
    "CheckpointError",
    "CheckpointIntegrityError",
    "CheckpointNotFoundError",
    "CheckpointPhase",
    "CheckpointStore",
    "CheckpointStoreError",
    "CheckpointValidationError",
    "CheckpointWorkflowMismatchError",
    "CheckpointedWorkflowRunner",
    "FileCheckpointStore",
    "InMemoryCheckpointStore",
]
