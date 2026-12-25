"""Hexagonal repository, outbox, and secret-vault protocols."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from ..domain.enums import RunStatus
from ..domain.models import WorkflowDefinition
from ..engine.models import WorkflowRun
from .models import OutboxEvent


@runtime_checkable
class WorkflowRepository(Protocol):
    """Persistence port for immutable workflow definitions."""

    def get(self, workflow_id: str) -> WorkflowDefinition | None: ...

    def get_version(self, workflow_id: str) -> int | None: ...

    def get_with_version(
        self,
        workflow_id: str,
    ) -> tuple[WorkflowDefinition, int] | None: ...

    def save(
        self,
        workflow: WorkflowDefinition,
        *,
        expected_version: int | None = None,
    ) -> int: ...

    def delete(
        self,
        workflow_id: str,
        *,
        expected_version: int | None = None,
    ) -> bool: ...

    def list(self, *, limit: int = 100, offset: int = 0) -> list[WorkflowDefinition]: ...

    def count(self) -> int: ...


@runtime_checkable
class RunRepository(Protocol):
    """Persistence port for mutable workflow run snapshots."""

    def get(self, run_id: str) -> WorkflowRun | None: ...

    def get_version(self, run_id: str) -> int | None: ...

    def get_with_version(self, run_id: str) -> tuple[WorkflowRun, int] | None: ...

    def save(
        self,
        run: WorkflowRun,
        *,
        expected_version: int | None = None,
    ) -> int: ...

    def delete(
        self,
        run_id: str,
        *,
        expected_version: int | None = None,
    ) -> bool: ...

    def list(
        self,
        *,
        workflow_id: str | None = None,
        status: RunStatus | str | None = None,
        started_after: datetime | None = None,
        started_before: datetime | None = None,
        finished_after: datetime | None = None,
        finished_before: datetime | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[WorkflowRun]: ...

    def count(
        self,
        *,
        workflow_id: str | None = None,
        status: RunStatus | str | None = None,
        started_after: datetime | None = None,
        started_before: datetime | None = None,
        finished_after: datetime | None = None,
        finished_before: datetime | None = None,
    ) -> int: ...


@runtime_checkable
class OutboxStore(Protocol):
    """Transactional outbox storage port."""

    def enqueue(
        self,
        event: OutboxEvent | str | None = None,
        event_type: str | None = None,
        payload: Mapping[str, Any] | None = None,
        *,
        aggregate: str | None = None,
        event_id: str | None = None,
        created_at: datetime | None = None,
        next_attempt_at: datetime | None = None,
    ) -> OutboxEvent: ...

    def get(self, event_id: str) -> OutboxEvent | None: ...

    def claim(
        self,
        now: datetime | None = None,
        *,
        limit: int = 10,
        lease_seconds: float = 60.0,
    ) -> list[OutboxEvent]: ...

    def mark_published(
        self,
        event_id: str,
        *,
        published_at: datetime | None = None,
    ) -> OutboxEvent: ...

    def mark_failed(
        self,
        event_id: str,
        *,
        now: datetime | None = None,
        base_delay: float = 5.0,
        max_delay: float = 3600.0,
    ) -> OutboxEvent: ...


@runtime_checkable
class SecretVault(Protocol):
    """Read-only secret lookup port keyed by reference name."""

    def get(self, name: str) -> str: ...


__all__ = [
    "OutboxStore",
    "RunRepository",
    "SecretVault",
    "WorkflowRepository",
]
