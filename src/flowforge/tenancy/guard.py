"""Workspace-isolated repository guard, quota enforcement, and audit hooks."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from threading import RLock
from typing import Any, Protocol, runtime_checkable

from ..domain.enums import RunStatus
from ..domain.models import WorkflowDefinition
from ..engine.models import WorkflowRun
from ..persistence.protocols import RunRepository, WorkflowRepository
from .errors import (
    CrossTenantAccessError,
    TenancyAuditError,
    TenancyValidationError,
    WorkspaceQuotaExceededError,
)
from .models import (
    Permission,
    WorkspaceQuota,
    ensure_utc,
    validate_identifier,
    validate_workspace_id,
)

_FETCH_BATCH_SIZE = 256
_ACTIVE_RUN_STATUSES = frozenset({RunStatus.PENDING, RunStatus.RUNNING})


@runtime_checkable
class TenancyAuditSink(Protocol):
    """Duck-typed audit sink compatible with ``InMemoryAuditLog.append``."""

    def append(
        self,
        actor_id: str,
        action: str,
        resource_type: str,
        resource_id: str,
        outcome: Any,
        request_id: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        occurred_at: datetime | None = None,
    ) -> Any: ...


TenancyClock = Callable[[], datetime]
QuotaProvider = Callable[[str], WorkspaceQuota]
PermissionAuthorizer = Callable[[Permission], None]


def default_workspace_quota(workspace_id: str) -> WorkspaceQuota:
    """Return the default quota for a workspace."""

    return WorkspaceQuota(workspace_id=validate_workspace_id(workspace_id))


def _validate_pagination(limit: object, offset: object) -> tuple[int, int]:
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise TenancyValidationError(
            "limit must be a positive integer",
            details={"field": "limit", "value_type": type(limit).__name__},
        )
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise TenancyValidationError(
            "offset must be a non-negative integer",
            details={"field": "offset", "value_type": type(offset).__name__},
        )
    return limit, offset


class RepositoryIsolationGuard:
    """Wrap repositories with tenant ownership, filtering, quotas, and auditing.

    All access to the wrapped repositories must go through the scoped views
    returned by :meth:`workflow_repository` and :meth:`run_repository`. The
    guard rejects unowned and cross-tenant records, filters list/count output
    to the bound workspace, and atomically enforces workspace quotas.
    """

    def __init__(
        self,
        workflows: WorkflowRepository,
        runs: RunRepository,
        *,
        audit_hook: TenancyAuditSink | None = None,
        quota_provider: QuotaProvider | None = None,
        clock: TenancyClock | None = None,
    ) -> None:
        if not isinstance(workflows, WorkflowRepository):
            raise TenancyValidationError(
                "workflows must implement WorkflowRepository",
                details={"field": "workflows"},
            )
        if not isinstance(runs, RunRepository):
            raise TenancyValidationError(
                "runs must implement RunRepository",
                details={"field": "runs"},
            )
        self._workflows = workflows
        self._runs = runs
        self._audit_hook = audit_hook
        self._quota_provider = quota_provider or default_workspace_quota
        self._clock = clock
        self._workflow_owners: dict[str, str] = {}
        self._run_owners: dict[str, str] = {}
        self._lock = RLock()

    def workflow_repository(
        self,
        workspace_id: str,
        *,
        actor_id: str | None = None,
        authorize: PermissionAuthorizer | None = None,
    ) -> GuardedWorkflowRepository:
        """Return a workflow repository view hard-bound to *workspace_id*."""

        normalized = validate_workspace_id(workspace_id)
        if actor_id is not None:
            validate_identifier(actor_id, field_name="actor_id")
        if authorize is not None and not callable(authorize):
            raise TenancyValidationError(
                "authorize must be callable or None",
                details={"field": "authorize"},
            )
        return GuardedWorkflowRepository(self, normalized, actor_id, authorize)

    def run_repository(
        self,
        workspace_id: str,
        *,
        actor_id: str | None = None,
        authorize: PermissionAuthorizer | None = None,
    ) -> GuardedRunRepository:
        """Return a run repository view hard-bound to *workspace_id*."""

        normalized = validate_workspace_id(workspace_id)
        if actor_id is not None:
            validate_identifier(actor_id, field_name="actor_id")
        if authorize is not None and not callable(authorize):
            raise TenancyValidationError(
                "authorize must be callable or None",
                details={"field": "authorize"},
            )
        return GuardedRunRepository(self, normalized, actor_id, authorize)

    def _now(self) -> datetime:
        raw = datetime.now(timezone.utc) if self._clock is None else self._clock()
        return ensure_utc(raw, field_name="now")

    def _quota_for(self, workspace_id: str) -> WorkspaceQuota:
        quota = self._quota_provider(workspace_id)
        if not isinstance(quota, WorkspaceQuota) or quota.workspace_id != workspace_id:
            raise TenancyValidationError(
                "quota_provider returned an invalid workspace quota",
                details={"field": "quota_provider", "workspace_id": workspace_id},
            )
        return quota

    def _audit_denied(
        self,
        *,
        workspace_id: str,
        actor_id: str | None,
        action: str,
        resource_type: str,
        resource_id: str,
        operation: str,
        reason: str,
        extra: Mapping[str, Any] | None = None,
    ) -> None:
        if self._audit_hook is None:
            return
        metadata: dict[str, Any] = {
            "workspace_id": workspace_id,
            "operation": operation,
            "reason": reason,
        }
        if extra:
            metadata.update(extra)
        try:
            self._audit_hook.append(
                actor_id=actor_id or "system",
                action=action,
                resource_type=resource_type,
                resource_id=resource_id,
                outcome="denied",
                metadata=metadata,
                occurred_at=self._now(),
            )
        except Exception:
            raise TenancyAuditError() from None

    def _deny_cross_tenant(
        self,
        *,
        workspace_id: str,
        actor_id: str | None,
        resource_type: str,
        resource_id: str,
        operation: str,
    ) -> None:
        self._audit_denied(
            workspace_id=workspace_id,
            actor_id=actor_id,
            action="tenancy.cross_tenant_access",
            resource_type=resource_type,
            resource_id=resource_id,
            operation=operation,
            reason="cross_tenant_access",
        )
        raise CrossTenantAccessError(
            workspace_id=workspace_id,
            resource_type=resource_type,
            resource_id=resource_id,
            operation=operation,
        )

    def _deny_quota(
        self,
        *,
        workspace_id: str,
        actor_id: str | None,
        resource: str,
        limit: int,
        current: int,
    ) -> None:
        self._audit_denied(
            workspace_id=workspace_id,
            actor_id=actor_id,
            action="tenancy.quota_denied",
            resource_type="workspace",
            resource_id=workspace_id,
            operation="quota.check",
            reason="quota_exceeded",
            extra={"resource": resource, "limit": limit, "current": current},
        )
        raise WorkspaceQuotaExceededError(
            workspace_id=workspace_id,
            resource=resource,
            limit=limit,
            current=current,
        )

    def _read_owned(
        self,
        owners: dict[str, str],
        getter: Callable[[str], Any],
        *,
        workspace_id: str,
        resource_id: str,
        resource_type: str,
        operation: str,
        actor_id: str | None,
    ) -> Any:
        with self._lock:
            owner = owners.get(resource_id)
            if owner is not None and owner != workspace_id:
                self._deny_cross_tenant(
                    workspace_id=workspace_id,
                    actor_id=actor_id,
                    resource_type=resource_type,
                    resource_id=resource_id,
                    operation=operation,
                )
            item = getter(resource_id)
            if owner is None:
                if item is not None:
                    self._deny_cross_tenant(
                        workspace_id=workspace_id,
                        actor_id=actor_id,
                        resource_type=resource_type,
                        resource_id=resource_id,
                        operation=operation,
                    )
                return None
            if item is None:
                owners.pop(resource_id, None)
            return item

    def _delete_owned(
        self,
        owners: dict[str, str],
        getter: Callable[[str], Any],
        deleter: Callable[..., bool],
        *,
        workspace_id: str,
        resource_id: str,
        resource_type: str,
        operation: str,
        expected_version: int | None,
        actor_id: str | None,
    ) -> bool:
        with self._lock:
            owner = owners.get(resource_id)
            if owner is not None and owner != workspace_id:
                self._deny_cross_tenant(
                    workspace_id=workspace_id,
                    actor_id=actor_id,
                    resource_type=resource_type,
                    resource_id=resource_id,
                    operation=operation,
                )
            if owner is None:
                if getter(resource_id) is not None:
                    self._deny_cross_tenant(
                        workspace_id=workspace_id,
                        actor_id=actor_id,
                        resource_type=resource_type,
                        resource_id=resource_id,
                        operation=operation,
                    )
                return False
            deleted = deleter(resource_id, expected_version=expected_version)
            if deleted:
                owners.pop(resource_id, None)
            return deleted

    def _iter_workspace_workflows(self, workspace_id: str) -> Iterator[WorkflowDefinition]:
        offset = 0
        while True:
            batch = self._workflows.list(limit=_FETCH_BATCH_SIZE, offset=offset)
            if not batch:
                return
            for workflow in batch:
                if self._workflow_owners.get(workflow.id) == workspace_id:
                    yield workflow
            if len(batch) < _FETCH_BATCH_SIZE:
                return
            offset += len(batch)

    def _iter_workspace_runs(
        self,
        workspace_id: str,
        *,
        workflow_id: str | None = None,
        status: RunStatus | str | None = None,
        started_after: datetime | None = None,
        started_before: datetime | None = None,
        finished_after: datetime | None = None,
        finished_before: datetime | None = None,
    ) -> Iterator[WorkflowRun]:
        offset = 0
        while True:
            batch = self._runs.list(
                workflow_id=workflow_id,
                status=status,
                started_after=started_after,
                started_before=started_before,
                finished_after=finished_after,
                finished_before=finished_before,
                limit=_FETCH_BATCH_SIZE,
                offset=offset,
            )
            if not batch:
                return
            for run in batch:
                if self._run_owners.get(run.run_id) == workspace_id:
                    yield run
            if len(batch) < _FETCH_BATCH_SIZE:
                return
            offset += len(batch)

    def _save_workflow(
        self,
        workspace_id: str,
        workflow: WorkflowDefinition,
        expected_version: int | None,
        actor_id: str | None,
    ) -> int:
        if not isinstance(workflow, WorkflowDefinition):
            raise TenancyValidationError(
                "workflow must be a WorkflowDefinition",
                details={"field": "workflow"},
            )
        with self._lock:
            owner = self._workflow_owners.get(workflow.id)
            if owner is not None and owner != workspace_id:
                self._deny_cross_tenant(
                    workspace_id=workspace_id,
                    actor_id=actor_id,
                    resource_type="workflow",
                    resource_id=workflow.id,
                    operation="workflow.save",
                )
            if owner is None and self._workflows.get(workflow.id) is not None:
                self._deny_cross_tenant(
                    workspace_id=workspace_id,
                    actor_id=actor_id,
                    resource_type="workflow",
                    resource_id=workflow.id,
                    operation="workflow.save",
                )
            claimed = owner is None
            if claimed:
                quota = self._quota_for(workspace_id)
                current = sum(1 for _ in self._iter_workspace_workflows(workspace_id))
                if current >= quota.max_workflows:
                    self._deny_quota(
                        workspace_id=workspace_id,
                        actor_id=actor_id,
                        resource="workflows",
                        limit=quota.max_workflows,
                        current=current,
                    )
                self._workflow_owners[workflow.id] = workspace_id
            try:
                return self._workflows.save(workflow, expected_version=expected_version)
            except Exception:
                if claimed and self._workflow_owners.get(workflow.id) == workspace_id:
                    self._workflow_owners.pop(workflow.id, None)
                raise

    def _save_run(
        self,
        workspace_id: str,
        run: WorkflowRun,
        expected_version: int | None,
        actor_id: str | None,
    ) -> int:
        if not isinstance(run, WorkflowRun):
            raise TenancyValidationError(
                "run must be a WorkflowRun",
                details={"field": "run"},
            )
        with self._lock:
            owner = self._run_owners.get(run.run_id)
            if owner is not None and owner != workspace_id:
                self._deny_cross_tenant(
                    workspace_id=workspace_id,
                    actor_id=actor_id,
                    resource_type="run",
                    resource_id=run.run_id,
                    operation="run.save",
                )
            existing = self._runs.get(run.run_id) if owner is not None else None
            if owner is not None and existing is None:
                self._run_owners.pop(run.run_id, None)
                owner = None
            if owner is None and self._runs.get(run.run_id) is not None:
                self._deny_cross_tenant(
                    workspace_id=workspace_id,
                    actor_id=actor_id,
                    resource_type="run",
                    resource_id=run.run_id,
                    operation="run.save",
                )
            workflow_owner = self._workflow_owners.get(run.workflow_id)
            if workflow_owner is not None and workflow_owner != workspace_id:
                self._deny_cross_tenant(
                    workspace_id=workspace_id,
                    actor_id=actor_id,
                    resource_type="workflow",
                    resource_id=run.workflow_id,
                    operation="run.save.workflow",
                )
            if workflow_owner is None and self._workflows.get(run.workflow_id) is not None:
                self._deny_cross_tenant(
                    workspace_id=workspace_id,
                    actor_id=actor_id,
                    resource_type="workflow",
                    resource_id=run.workflow_id,
                    operation="run.save.workflow",
                )
            new_active = run.status in _ACTIVE_RUN_STATUSES
            existing_active = existing is not None and existing.status in _ACTIVE_RUN_STATUSES
            if new_active and not existing_active:
                quota = self._quota_for(workspace_id)
                current = sum(
                    1
                    for candidate in self._iter_workspace_runs(workspace_id)
                    if candidate.run_id != run.run_id
                    and candidate.status in _ACTIVE_RUN_STATUSES
                )
                if current >= quota.max_concurrent_runs:
                    self._deny_quota(
                        workspace_id=workspace_id,
                        actor_id=actor_id,
                        resource="concurrent_runs",
                        limit=quota.max_concurrent_runs,
                        current=current,
                    )
            claimed = owner is None
            if claimed:
                self._run_owners[run.run_id] = workspace_id
            try:
                return self._runs.save(run, expected_version=expected_version)
            except Exception:
                if claimed and self._run_owners.get(run.run_id) == workspace_id:
                    self._run_owners.pop(run.run_id, None)
                raise

    def _list_workflows(
        self,
        workspace_id: str,
        limit: int,
        offset: int,
    ) -> list[WorkflowDefinition]:
        normalized_limit, normalized_offset = _validate_pagination(limit, offset)
        with self._lock:
            matching = list(self._iter_workspace_workflows(workspace_id))
        return matching[normalized_offset : normalized_offset + normalized_limit]

    def _count_workflows(self, workspace_id: str) -> int:
        with self._lock:
            return sum(1 for _ in self._iter_workspace_workflows(workspace_id))

    def _list_runs(
        self,
        workspace_id: str,
        filters: Mapping[str, Any],
        limit: int,
        offset: int,
    ) -> list[WorkflowRun]:
        normalized_limit, normalized_offset = _validate_pagination(limit, offset)
        with self._lock:
            matching = list(self._iter_workspace_runs(workspace_id, **filters))
        return matching[normalized_offset : normalized_offset + normalized_limit]

    def _count_runs(self, workspace_id: str, filters: Mapping[str, Any]) -> int:
        with self._lock:
            return sum(1 for _ in self._iter_workspace_runs(workspace_id, **filters))


@dataclass(frozen=True, slots=True)
class GuardedWorkflowRepository:
    """A ``WorkflowRepository`` view restricted to one workspace."""

    _guard: RepositoryIsolationGuard = field(repr=False)
    workspace_id: str
    actor_id: str | None = field(default=None, repr=False)
    authorize: PermissionAuthorizer | None = field(default=None, repr=False)

    def _check(self, permission: Permission) -> None:
        if self.authorize is not None:
            self.authorize(permission)

    def _read(self, method: str, workflow_id: str) -> Any:
        self._check(Permission.WORKFLOWS_READ)
        return self._guard._read_owned(
            self._guard._workflow_owners,
            getattr(self._guard._workflows, method),
            workspace_id=self.workspace_id,
            resource_id=workflow_id,
            resource_type="workflow",
            operation=f"workflow.{method}",
            actor_id=self.actor_id,
        )

    def get(self, workflow_id: str) -> WorkflowDefinition | None:
        return self._read("get", workflow_id)

    def get_version(self, workflow_id: str) -> int | None:
        return self._read("get_version", workflow_id)

    def get_with_version(
        self,
        workflow_id: str,
    ) -> tuple[WorkflowDefinition, int] | None:
        return self._read("get_with_version", workflow_id)

    def save(
        self,
        workflow: WorkflowDefinition,
        *,
        expected_version: int | None = None,
    ) -> int:
        self._check(Permission.WORKFLOWS_WRITE)
        return self._guard._save_workflow(
            self.workspace_id,
            workflow,
            expected_version,
            self.actor_id,
        )

    def delete(
        self,
        workflow_id: str,
        *,
        expected_version: int | None = None,
    ) -> bool:
        self._check(Permission.WORKFLOWS_DELETE)
        return self._guard._delete_owned(
            self._guard._workflow_owners,
            self._guard._workflows.get,
            self._guard._workflows.delete,
            workspace_id=self.workspace_id,
            resource_id=workflow_id,
            resource_type="workflow",
            operation="workflow.delete",
            expected_version=expected_version,
            actor_id=self.actor_id,
        )

    def list(self, *, limit: int = 100, offset: int = 0) -> list[WorkflowDefinition]:
        self._check(Permission.WORKFLOWS_READ)
        return self._guard._list_workflows(self.workspace_id, limit, offset)

    def count(self) -> int:
        self._check(Permission.WORKFLOWS_READ)
        return self._guard._count_workflows(self.workspace_id)


@dataclass(frozen=True, slots=True)
class GuardedRunRepository:
    """A ``RunRepository`` view restricted to one workspace."""

    _guard: RepositoryIsolationGuard = field(repr=False)
    workspace_id: str
    actor_id: str | None = field(default=None, repr=False)
    authorize: PermissionAuthorizer | None = field(default=None, repr=False)

    def _check(self, permission: Permission) -> None:
        if self.authorize is not None:
            self.authorize(permission)

    def _read(self, method: str, run_id: str) -> Any:
        self._check(Permission.RUNS_READ)
        return self._guard._read_owned(
            self._guard._run_owners,
            getattr(self._guard._runs, method),
            workspace_id=self.workspace_id,
            resource_id=run_id,
            resource_type="run",
            operation=f"run.{method}",
            actor_id=self.actor_id,
        )

    def get(self, run_id: str) -> WorkflowRun | None:
        return self._read("get", run_id)

    def get_version(self, run_id: str) -> int | None:
        return self._read("get_version", run_id)

    def get_with_version(self, run_id: str) -> tuple[WorkflowRun, int] | None:
        return self._read("get_with_version", run_id)

    def save(
        self,
        run: WorkflowRun,
        *,
        expected_version: int | None = None,
    ) -> int:
        self._check(Permission.RUNS_EXECUTE)
        return self._guard._save_run(
            self.workspace_id,
            run,
            expected_version,
            self.actor_id,
        )

    def delete(
        self,
        run_id: str,
        *,
        expected_version: int | None = None,
    ) -> bool:
        self._check(Permission.RUNS_CANCEL)
        return self._guard._delete_owned(
            self._guard._run_owners,
            self._guard._runs.get,
            self._guard._runs.delete,
            workspace_id=self.workspace_id,
            resource_id=run_id,
            resource_type="run",
            operation="run.delete",
            expected_version=expected_version,
            actor_id=self.actor_id,
        )

    def _filters(
        self,
        *,
        workflow_id: str | None,
        status: RunStatus | str | None,
        started_after: datetime | None,
        started_before: datetime | None,
        finished_after: datetime | None,
        finished_before: datetime | None,
    ) -> Mapping[str, Any]:
        return {
            "workflow_id": workflow_id,
            "status": status,
            "started_after": started_after,
            "started_before": started_before,
            "finished_after": finished_after,
            "finished_before": finished_before,
        }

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
    ) -> list[WorkflowRun]:
        self._check(Permission.RUNS_READ)
        filters = self._filters(
            workflow_id=workflow_id,
            status=status,
            started_after=started_after,
            started_before=started_before,
            finished_after=finished_after,
            finished_before=finished_before,
        )
        return self._guard._list_runs(self.workspace_id, filters, limit, offset)

    def count(
        self,
        *,
        workflow_id: str | None = None,
        status: RunStatus | str | None = None,
        started_after: datetime | None = None,
        started_before: datetime | None = None,
        finished_after: datetime | None = None,
        finished_before: datetime | None = None,
    ) -> int:
        self._check(Permission.RUNS_READ)
        filters = self._filters(
            workflow_id=workflow_id,
            status=status,
            started_after=started_after,
            started_before=started_before,
            finished_after=finished_after,
            finished_before=finished_before,
        )
        return self._guard._count_runs(self.workspace_id, filters)


__all__ = [
    "GuardedRunRepository",
    "GuardedWorkflowRepository",
    "PermissionAuthorizer",
    "QuotaProvider",
    "RepositoryIsolationGuard",
    "TenancyAuditSink",
    "TenancyClock",
    "default_workspace_quota",
]
