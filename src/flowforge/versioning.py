"""Content-addressed workflow version history, rollback, and diffing."""

from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from .domain.errors import FlowForgeError
from .domain.models import WorkflowDefinition
from .workflow_diff import WorkflowDiff, diff_workflows


class VersioningError(FlowForgeError):
    """Base exception for workflow version-store failures."""

    code = "VERSIONING_ERROR"


class VersionNotFoundError(VersioningError):
    """Raised when a requested workflow version does not exist."""

    code = "VERSION_NOT_FOUND"

    def __init__(self, workflow_id: str, version: int) -> None:
        self.workflow_id = workflow_id
        self.version = version
        super().__init__(
            f"Version {version} was not found for workflow {workflow_id!r}",
            details={"workflow_id": workflow_id, "version": version},
        )


def workflow_content_sha256(workflow: WorkflowDefinition) -> str:
    """Return the SHA-256 digest of a workflow's canonical JSON content."""

    if not isinstance(workflow, WorkflowDefinition):
        raise VersioningError(
            "workflow_content_sha256 expects a WorkflowDefinition instance",
            details={"value_type": type(workflow).__name__},
        )
    canonical = json.dumps(
        workflow.to_dict(),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class WorkflowVersion:
    """One immutable snapshot in a workflow's version history."""

    workflow_id: str
    version: int
    content_sha256: str
    workflow: WorkflowDefinition

    @property
    def version_number(self) -> int:
        return self.version

    @property
    def sha256(self) -> str:
        return self.content_sha256

    def to_dict(self) -> dict[str, Any]:
        return {
            "workflow_id": self.workflow_id,
            "version": self.version,
            "content_sha256": self.content_sha256,
            "workflow": self.workflow.to_dict(),
        }


@runtime_checkable
class WorkflowVersionStore(Protocol):
    """Storage port for monotonically versioned workflow snapshots."""

    def save(self, workflow: WorkflowDefinition) -> WorkflowVersion: ...

    def history(self, workflow_id: str) -> list[WorkflowVersion]: ...

    def get(self, workflow_id: str, version: int) -> WorkflowVersion | None: ...

    def rollback(self, workflow_id: str, version: int) -> WorkflowVersion: ...

    def diff(
        self, workflow_id: str, from_version: int, to_version: int
    ) -> WorkflowDiff: ...


class InMemoryWorkflowVersionStore:
    """Thread-safe in-memory implementation of :class:`WorkflowVersionStore`."""

    def __init__(self) -> None:
        self._history: dict[str, list[WorkflowVersion]] = {}
        self._lock = threading.RLock()

    def save(self, workflow: WorkflowDefinition) -> WorkflowVersion:
        digest = workflow_content_sha256(workflow)
        with self._lock:
            return self._append_locked(workflow, digest)

    def history(self, workflow_id: str) -> list[WorkflowVersion]:
        with self._lock:
            return list(self._history.get(workflow_id, ()))

    def list_versions(self, workflow_id: str) -> list[WorkflowVersion]:
        return self.history(workflow_id)

    def get(self, workflow_id: str, version: int) -> WorkflowVersion | None:
        with self._lock:
            return self._get_locked(workflow_id, version)

    def get_version(self, workflow_id: str, version: int) -> WorkflowVersion:
        with self._lock:
            return self._require_locked(workflow_id, version)

    def latest(self, workflow_id: str) -> WorkflowVersion | None:
        with self._lock:
            versions = self._history.get(workflow_id)
            return versions[-1] if versions else None

    def rollback(self, workflow_id: str, version: int) -> WorkflowVersion:
        with self._lock:
            target = self._require_locked(workflow_id, version)
            digest = workflow_content_sha256(target.workflow)
            return self._append_locked(target.workflow, digest)

    def diff(
        self, workflow_id: str, from_version: int, to_version: int
    ) -> WorkflowDiff:
        with self._lock:
            before = self._require_locked(workflow_id, from_version)
            after = self._require_locked(workflow_id, to_version)
        return diff_workflows(before.workflow, after.workflow)

    def _append_locked(
        self, workflow: WorkflowDefinition, digest: str
    ) -> WorkflowVersion:
        versions = self._history.setdefault(workflow.id, [])
        record = WorkflowVersion(
            workflow_id=workflow.id,
            version=len(versions) + 1,
            content_sha256=digest,
            workflow=workflow,
        )
        versions.append(record)
        return record

    def _get_locked(self, workflow_id: str, version: int) -> WorkflowVersion | None:
        versions = self._history.get(workflow_id)
        if not versions or isinstance(version, bool) or not isinstance(version, int):
            return None
        if version < 1 or version > len(versions):
            return None
        return versions[version - 1]

    def _require_locked(self, workflow_id: str, version: int) -> WorkflowVersion:
        record = self._get_locked(workflow_id, version)
        if record is None:
            raise VersionNotFoundError(workflow_id, version)
        return record


__all__ = [
    "VersioningError",
    "VersionNotFoundError",
    "WorkflowVersion",
    "WorkflowVersionStore",
    "InMemoryWorkflowVersionStore",
    "workflow_content_sha256",
]
