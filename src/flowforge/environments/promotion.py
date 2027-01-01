"""Release promotion workflow, deployment pointers, rollback, and JSON diffs."""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from threading import RLock
from typing import Any

from .errors import (
    DeploymentNotFoundError,
    EnvironmentValidationError,
    InvalidPromotionError,
    PromotionNotFoundError,
    ProtectionRuleError,
    RequiredVariableError,
    SnapshotNotFoundError,
    SnapshotValidationError,
)
from .models import (
    DeployAction,
    DeploymentRecord,
    Environment,
    EnvironmentTier,
    Promotion,
    PromotionStatus,
    ProtectionLevel,
    WorkflowSnapshot,
    canonical_json,
    ensure_utc,
    thaw_json,
    utc_now,
    validate_environment_id,
    validate_sha256,
)
from .variables import VariableStore

DEFAULT_TIER_RANKS: Mapping[EnvironmentTier, int] = {
    EnvironmentTier.DEV: 0,
    EnvironmentTier.STAGING: 1,
    EnvironmentTier.PROD: 2,
}


class DiffChange(StrEnum):
    """Kind of structural JSON difference."""

    ADDED = "added"
    REMOVED = "removed"
    CHANGED = "changed"


@dataclass(frozen=True, slots=True)
class DiffEntry:
    """One structural difference path with truncated JSON values."""

    path: str
    kind: DiffChange
    before: str | None
    after: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "kind": self.kind.value,
            "before": self.before,
            "after": self.after,
        }


_MISSING = object()


def _truncate_value(value: object, max_length: int) -> str | None:
    if value is _MISSING:
        return None
    try:
        rendered = canonical_json(value)
    except (TypeError, ValueError):
        rendered = repr(value)
    if len(rendered) <= max_length:
        return rendered
    return rendered[: max(0, max_length - 3)] + "..."


def _path_segment(path: str, key: str) -> str:
    if key.isidentifier():
        return f"{path}.{key}"
    return f"{path}[{json.dumps(key, ensure_ascii=False)}]"


def _diff_values(
    before: object,
    after: object,
    *,
    path: str,
    changes: list[DiffEntry],
    max_value_length: int,
) -> None:
    if isinstance(before, Mapping) and isinstance(after, Mapping):
        for key in sorted(set(before) | set(after)):
            child = _path_segment(path, str(key))
            if key not in before:
                changes.append(
                    DiffEntry(
                        child,
                        DiffChange.ADDED,
                        None,
                        _truncate_value(after[key], max_value_length),
                    )
                )
            elif key not in after:
                changes.append(
                    DiffEntry(
                        child,
                        DiffChange.REMOVED,
                        _truncate_value(before[key], max_value_length),
                        None,
                    )
                )
            else:
                _diff_values(
                    before[key],
                    after[key],
                    path=child,
                    changes=changes,
                    max_value_length=max_value_length,
                )
        return
    if isinstance(before, (list, tuple)) and isinstance(after, (list, tuple)):
        common = min(len(before), len(after))
        for index in range(common):
            _diff_values(
                before[index],
                after[index],
                path=f"{path}[{index}]",
                changes=changes,
                max_value_length=max_value_length,
            )
        for index in range(common, len(before)):
            changes.append(
                DiffEntry(
                    f"{path}[{index}]",
                    DiffChange.REMOVED,
                    _truncate_value(before[index], max_value_length),
                    None,
                )
            )
        for index in range(common, len(after)):
            changes.append(
                DiffEntry(
                    f"{path}[{index}]",
                    DiffChange.ADDED,
                    None,
                    _truncate_value(after[index], max_value_length),
                )
            )
        return
    if before != after:
        changes.append(
            DiffEntry(
                path,
                DiffChange.CHANGED,
                _truncate_value(before, max_value_length),
                _truncate_value(after, max_value_length),
            )
        )


def structural_diff(
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    *,
    max_value_length: int = 80,
) -> tuple[DiffEntry, ...]:
    """Return deterministic added/removed/changed paths for JSON content."""

    if isinstance(max_value_length, bool) or not isinstance(max_value_length, int):
        raise EnvironmentValidationError(
            "max_value_length must be a positive integer",
            details={"field": "max_value_length"},
        )
    if max_value_length < 4:
        raise EnvironmentValidationError(
            "max_value_length must be at least 4",
            details={"field": "max_value_length"},
        )
    if not isinstance(before, Mapping) or not isinstance(after, Mapping):
        raise SnapshotValidationError("structural diff inputs must be mappings")
    changes: list[DiffEntry] = []
    _diff_values(
        before,
        after,
        path="$",
        changes=changes,
        max_value_length=max_value_length,
    )
    return tuple(changes)


def _validate_actor(actor: object, *, field_name: str) -> str:
    if not isinstance(actor, str) or not actor.strip() or len(actor) > 128:
        raise InvalidPromotionError(
            f"{field_name} must be a non-empty string",
            details={"field": field_name},
        )
    if any(ord(char) < 32 for char in actor):
        raise InvalidPromotionError(
            f"{field_name} contains control characters",
            details={"field": field_name},
        )
    return actor


class PromotionService:
    """Thread-safe promotion orchestration with explicit protection policies."""

    def __init__(
        self,
        environments: Mapping[str, Environment] | None = None,
        *,
        variable_store: VariableStore | None = None,
        clock: object | None = None,
        enforce_tier_order: bool = True,
        tier_ranks: Mapping[EnvironmentTier | str, int] | None = None,
    ) -> None:
        self._lock = RLock()
        self._clock = clock
        self._enforce_tier_order = bool(enforce_tier_order)
        self._tier_ranks: dict[EnvironmentTier, int] = dict(DEFAULT_TIER_RANKS)
        if tier_ranks is not None:
            for tier, rank in tier_ranks.items():
                resolved = tier if isinstance(tier, EnvironmentTier) else EnvironmentTier(tier)
                if isinstance(rank, bool) or not isinstance(rank, int):
                    raise EnvironmentValidationError(
                        "tier ranks must be integers",
                        details={"tier": str(tier)},
                    )
                self._tier_ranks[resolved] = rank
        self._variable_store = variable_store or VariableStore(
            environments,
            clock=clock,
        )
        for environment in (environments or {}).values():
            self._variable_store.register_environment(environment)
        self._snapshots: dict[str, WorkflowSnapshot] = {}
        self._promotions: dict[str, Promotion] = {}
        self._deployments: dict[tuple[str, str], list[DeploymentRecord]] = {}
        self._current: dict[tuple[str, str], DeploymentRecord] = {}

    @property
    def variable_store(self) -> VariableStore:
        return self._variable_store

    def _now(self) -> datetime:
        return utc_now(self._clock)

    def register_environment(self, environment: Environment) -> None:
        """Make an environment available to promotions."""

        self._variable_store.register_environment(environment)

    def _environment(self, environment_id: str) -> Environment:
        return self._variable_store.environment(environment_id)

    def requires_approval(self, environment_id: str) -> bool:
        """Return whether targeting an environment requires an approval step."""

        environment = self._environment(environment_id)
        if environment.protection_level is not ProtectionLevel.NONE:
            return True
        return environment.tier in (EnvironmentTier.STAGING, EnvironmentTier.PROD)

    def requires_four_eyes(self, environment_id: str) -> bool:
        """Return whether approval must come from someone other than requester."""

        environment = self._environment(environment_id)
        return (
            environment.tier is EnvironmentTier.PROD
            or environment.protection_level is ProtectionLevel.STRICT
        )

    def create_snapshot(
        self,
        workflow_id: str,
        version: str,
        content: Mapping[str, Any],
        *,
        created_by: str,
        source_environment: str | None = None,
        now: datetime | None = None,
    ) -> WorkflowSnapshot:
        """Create or reuse an immutable content-addressed workflow snapshot."""

        if source_environment is not None:
            self._environment(source_environment)
        timestamp = ensure_utc(now, field_name="now") if now is not None else self._now()
        snapshot = WorkflowSnapshot(
            workflow_id=workflow_id,
            version=version,
            content=content,
            created_at=timestamp,
            created_by=created_by,
            source_environment=source_environment,
        )
        with self._lock:
            existing = self._snapshots.get(snapshot.content_hash)
            if existing is not None:
                if existing.workflow_id != snapshot.workflow_id:
                    raise SnapshotValidationError(
                        "snapshot hash is already associated with another workflow",
                        details={
                            "content_hash": snapshot.content_hash,
                            "workflow_id": existing.workflow_id,
                        },
                    )
                return existing
            self._snapshots[snapshot.content_hash] = snapshot
            return snapshot

    def register_snapshot(self, snapshot: WorkflowSnapshot) -> WorkflowSnapshot:
        """Register a validated snapshot, typically during state import."""

        if not isinstance(snapshot, WorkflowSnapshot):
            raise SnapshotValidationError(
                "register_snapshot expects a WorkflowSnapshot",
                details={"value_type": type(snapshot).__name__},
            )
        with self._lock:
            existing = self._snapshots.get(snapshot.content_hash)
            if existing is not None and existing.workflow_id != snapshot.workflow_id:
                raise SnapshotValidationError(
                    "snapshot hash is already associated with another workflow",
                    details={
                        "content_hash": snapshot.content_hash,
                        "workflow_id": existing.workflow_id,
                    },
                )
            self._snapshots[snapshot.content_hash] = snapshot
            return snapshot

    def get_snapshot(self, snapshot_hash: str) -> WorkflowSnapshot:
        """Return a snapshot by content hash or raise SnapshotNotFoundError."""

        normalized = validate_sha256(snapshot_hash, field_name="snapshot_hash")
        with self._lock:
            snapshot = self._snapshots.get(normalized)
        if snapshot is None:
            raise SnapshotNotFoundError(normalized)
        return snapshot

    def list_snapshots(self, workflow_id: str | None = None) -> tuple[WorkflowSnapshot, ...]:
        """List snapshots in deterministic creation order."""

        with self._lock:
            snapshots = [
                snapshot
                for snapshot in self._snapshots.values()
                if workflow_id is None or snapshot.workflow_id == workflow_id
            ]
        snapshots.sort(key=lambda item: (item.created_at, item.content_hash))
        return tuple(snapshots)

    def _check_tier_order(self, from_env: Environment, to_env: Environment) -> None:
        if not self._enforce_tier_order:
            return
        from_rank = self._tier_ranks.get(from_env.tier)
        to_rank = self._tier_ranks.get(to_env.tier)
        if from_rank is None or to_rank is None or to_rank != from_rank + 1:
            raise ProtectionRuleError(
                f"Promotion from {from_env.id!r} ({from_env.tier.value}) to "
                f"{to_env.id!r} ({to_env.tier.value}) violates tier order",
                rule="tier_order",
                environment=to_env.id,
                details={
                    "from_env": from_env.id,
                    "from_tier": from_env.tier.value,
                    "to_env": to_env.id,
                    "to_tier": to_env.tier.value,
                },
            )

    def _check_source_deployment(
        self,
        workflow_id: str,
        from_env: str,
        snapshot_hash: str,
        *,
        force: bool,
    ) -> None:
        if force:
            return
        current = self._current.get((from_env, workflow_id))
        if current is None or current.snapshot_hash != snapshot_hash:
            raise ProtectionRuleError(
                f"Snapshot {snapshot_hash!r} is not currently deployed in {from_env!r}",
                rule="source_deployment",
                environment=from_env,
                details={
                    "workflow_id": workflow_id,
                    "expected": current.snapshot_hash if current else None,
                    "actual": snapshot_hash,
                },
            )

    def _check_required_variables(self, environment_id: str) -> None:
        try:
            self._variable_store.validate_required(environment_id)
        except RequiredVariableError as exc:
            raise ProtectionRuleError(
                f"Target environment {environment_id!r} is missing required variables",
                rule="required_variables",
                environment=environment_id,
                details={"missing": list(exc.missing)},
            ) from exc

    def request_promotion(
        self,
        workflow_id: str,
        from_env: str,
        to_env: str,
        snapshot_hash: str,
        requested_by: str,
        *,
        notes: str = "",
        force: bool = False,
        promotion_id: str | None = None,
        now: datetime | None = None,
    ) -> Promotion:
        """Request a promotion after validating source state and target rules."""

        source = self._environment(from_env)
        target = self._environment(to_env)
        if source.id == target.id:
            raise InvalidPromotionError(
                "promotion source and target environments must differ",
                details={"from_env": source.id, "to_env": target.id},
            )
        actor = _validate_actor(requested_by, field_name="requested_by")
        snapshot = self.get_snapshot(snapshot_hash)
        if snapshot.workflow_id != workflow_id:
            raise InvalidPromotionError(
                "snapshot does not belong to the requested workflow",
                details={
                    "workflow_id": workflow_id,
                    "snapshot_workflow_id": snapshot.workflow_id,
                },
            )
        self._check_tier_order(source, target)
        self._check_source_deployment(
            workflow_id,
            source.id,
            snapshot.content_hash,
            force=force,
        )
        self._check_required_variables(target.id)
        timestamp = ensure_utc(now, field_name="now") if now is not None else self._now()
        identifier = promotion_id or f"prm_{uuid.uuid4().hex[:12]}"
        promotion = Promotion(
            id=identifier,
            workflow_id=workflow_id,
            from_env=source.id,
            to_env=target.id,
            snapshot_hash=snapshot.content_hash,
            requested_by=actor,
            created_at=timestamp,
            notes=notes,
            force=force,
        )
        with self._lock:
            if promotion.id in self._promotions:
                raise InvalidPromotionError(
                    f"Promotion {promotion.id!r} already exists",
                    promotion_id=promotion.id,
                    rule="duplicate_id",
                )
            self._promotions[promotion.id] = promotion
        return promotion

    def get_promotion(self, promotion_id: str) -> Promotion:
        """Return a promotion or raise PromotionNotFoundError."""

        with self._lock:
            promotion = self._promotions.get(promotion_id)
        if promotion is None:
            raise PromotionNotFoundError(promotion_id)
        return promotion

    def register_promotion(self, promotion: Promotion) -> Promotion:
        """Register a promotion record, typically during state import."""

        if not isinstance(promotion, Promotion):
            raise EnvironmentValidationError(
                "register_promotion expects a Promotion",
                details={"value_type": type(promotion).__name__},
            )
        with self._lock:
            self._promotions[promotion.id] = promotion
            return promotion

    def approve(
        self,
        promotion_id: str,
        approver: str,
        *,
        notes: str | None = None,
        now: datetime | None = None,
    ) -> Promotion:
        """Approve a pending promotion, enforcing four-eyes when required."""

        actor = _validate_actor(approver, field_name="approver")
        timestamp = ensure_utc(now, field_name="now") if now is not None else self._now()
        with self._lock:
            promotion = self.get_promotion(promotion_id)
            if promotion.status is not PromotionStatus.PENDING:
                raise InvalidPromotionError(
                    f"Cannot approve promotion in state {promotion.status.value!r}",
                    promotion_id=promotion.id,
                    rule="invalid_state",
                    details={"status": promotion.status.value},
                )
            if self.requires_four_eyes(promotion.to_env) and actor == promotion.requested_by:
                raise ProtectionRuleError(
                    "Production promotions require approval by a different user",
                    rule="four_eyes",
                    promotion_id=promotion.id,
                    environment=promotion.to_env,
                    details={"requested_by": promotion.requested_by, "approver": actor},
                )
            updated = Promotion(
                id=promotion.id,
                workflow_id=promotion.workflow_id,
                from_env=promotion.from_env,
                to_env=promotion.to_env,
                snapshot_hash=promotion.snapshot_hash,
                requested_by=promotion.requested_by,
                created_at=promotion.created_at,
                status=PromotionStatus.APPROVED,
                approved_by=actor,
                approved_at=timestamp,
                applied_at=promotion.applied_at,
                rejected_at=promotion.rejected_at,
                rolled_back_at=promotion.rolled_back_at,
                updated_at=timestamp,
                notes=promotion.notes if notes is None else notes,
                force=promotion.force,
            )
            self._promotions[promotion.id] = updated
            return updated

    def reject(
        self,
        promotion_id: str,
        approver: str,
        *,
        notes: str | None = None,
        now: datetime | None = None,
    ) -> Promotion:
        """Reject a pending promotion."""

        actor = _validate_actor(approver, field_name="approver")
        timestamp = ensure_utc(now, field_name="now") if now is not None else self._now()
        with self._lock:
            promotion = self.get_promotion(promotion_id)
            if promotion.status is not PromotionStatus.PENDING:
                raise InvalidPromotionError(
                    f"Cannot reject promotion in state {promotion.status.value!r}",
                    promotion_id=promotion.id,
                    rule="invalid_state",
                    details={"status": promotion.status.value},
                )
            updated = Promotion(
                id=promotion.id,
                workflow_id=promotion.workflow_id,
                from_env=promotion.from_env,
                to_env=promotion.to_env,
                snapshot_hash=promotion.snapshot_hash,
                requested_by=promotion.requested_by,
                created_at=promotion.created_at,
                status=PromotionStatus.REJECTED,
                approved_by=promotion.approved_by,
                approved_at=promotion.approved_at,
                applied_at=promotion.applied_at,
                rejected_at=timestamp,
                rolled_back_at=promotion.rolled_back_at,
                updated_at=timestamp,
                notes=promotion.notes if notes is None else notes,
                force=promotion.force,
            )
            self._promotions[promotion.id] = updated
            return updated

    def apply(
        self,
        promotion_id: str,
        actor: str,
        *,
        force: bool = False,
        now: datetime | None = None,
    ) -> Promotion:
        """Apply an approved promotion and advance the environment pointer."""

        deployer = _validate_actor(actor, field_name="actor")
        timestamp = ensure_utc(now, field_name="now") if now is not None else self._now()
        with self._lock:
            promotion = self.get_promotion(promotion_id)
            if promotion.status not in (PromotionStatus.PENDING, PromotionStatus.APPROVED):
                raise InvalidPromotionError(
                    f"Cannot apply promotion in state {promotion.status.value!r}",
                    promotion_id=promotion.id,
                    rule="invalid_state",
                    details={"status": promotion.status.value},
                )
            if self.requires_approval(promotion.to_env) and promotion.status is not PromotionStatus.APPROVED:
                raise ProtectionRuleError(
                    "Promotion requires approval before it can be applied",
                    rule="approval_required",
                    promotion_id=promotion.id,
                    environment=promotion.to_env,
                )
            if (
                self.requires_four_eyes(promotion.to_env)
                and promotion.approved_by == promotion.requested_by
            ):
                raise ProtectionRuleError(
                    "Production promotions require approval by a different user",
                    rule="four_eyes",
                    promotion_id=promotion.id,
                    environment=promotion.to_env,
                )
            snapshot = self.get_snapshot(promotion.snapshot_hash)
            if snapshot.workflow_id != promotion.workflow_id:
                raise InvalidPromotionError(
                    "snapshot does not belong to the promotion workflow",
                    promotion_id=promotion.id,
                    rule="snapshot_workflow",
                )
            self._check_source_deployment(
                promotion.workflow_id,
                promotion.from_env,
                promotion.snapshot_hash,
                force=promotion.force or force,
            )
            self._check_required_variables(promotion.to_env)
            key = (promotion.to_env, promotion.workflow_id)
            current = self._current.get(key)
            record = DeploymentRecord(
                environment=promotion.to_env,
                workflow_id=promotion.workflow_id,
                snapshot_hash=promotion.snapshot_hash,
                deployed_at=timestamp,
                deployed_by=deployer,
                previous_hash=current.snapshot_hash if current else None,
                action=DeployAction.DEPLOY,
                promotion_id=promotion.id,
            )
            self._deployments.setdefault(key, []).append(record)
            self._current[key] = record
            updated = Promotion(
                id=promotion.id,
                workflow_id=promotion.workflow_id,
                from_env=promotion.from_env,
                to_env=promotion.to_env,
                snapshot_hash=promotion.snapshot_hash,
                requested_by=promotion.requested_by,
                created_at=promotion.created_at,
                status=PromotionStatus.APPLIED,
                approved_by=promotion.approved_by,
                approved_at=promotion.approved_at,
                applied_at=timestamp,
                rejected_at=promotion.rejected_at,
                rolled_back_at=promotion.rolled_back_at,
                updated_at=timestamp,
                notes=promotion.notes,
                force=promotion.force,
            )
            self._promotions[promotion.id] = updated
            return updated

    def record_deployment(self, record: DeploymentRecord) -> DeploymentRecord:
        """Append an existing deployment record and update its pointer."""

        if not isinstance(record, DeploymentRecord):
            raise EnvironmentValidationError(
                "record_deployment expects a DeploymentRecord",
                details={"value_type": type(record).__name__},
            )
        self._environment(record.environment)
        with self._lock:
            key = (record.environment, record.workflow_id)
            self._deployments.setdefault(key, []).append(record)
            current = self._current.get(key)
            if current is None or record.deployed_at >= current.deployed_at:
                self._current[key] = record
            return record

    def rollback(
        self,
        environment_id: str,
        workflow_id: str,
        actor: str,
        *,
        to_hash: str | None = None,
        now: datetime | None = None,
    ) -> DeploymentRecord:
        """Restore a previous deployment by appending a rollback record."""

        environment = validate_environment_id(environment_id)
        deployer = _validate_actor(actor, field_name="actor")
        timestamp = ensure_utc(now, field_name="now") if now is not None else self._now()
        with self._lock:
            self._environment(environment)
            key = (environment, workflow_id)
            history = self._deployments.get(key, [])
            current = self._current.get(key)
            if current is None or not history:
                raise DeploymentNotFoundError(environment, workflow_id)
            target_hash = to_hash
            if target_hash is not None:
                target_hash = validate_sha256(target_hash, field_name="to_hash")
                if target_hash == current.snapshot_hash:
                    raise InvalidPromotionError(
                        "rollback target is already the current deployment",
                        rule="rollback_noop",
                    )
                if not any(record.snapshot_hash == target_hash for record in history):
                    raise InvalidPromotionError(
                        "rollback target was never deployed in this environment",
                        rule="rollback_target",
                        details={"to_hash": target_hash},
                    )
            else:
                for record in reversed(history):
                    if record.snapshot_hash != current.snapshot_hash:
                        target_hash = record.snapshot_hash
                        break
                if target_hash is None:
                    raise InvalidPromotionError(
                        "no previous deployment is available for rollback",
                        rule="rollback_unavailable",
                        details={"environment": environment, "workflow_id": workflow_id},
                    )
            self.get_snapshot(target_hash)
            record = DeploymentRecord(
                environment=environment,
                workflow_id=workflow_id,
                snapshot_hash=target_hash,
                deployed_at=timestamp,
                deployed_by=deployer,
                previous_hash=current.snapshot_hash,
                action=DeployAction.ROLLBACK,
            )
            history.append(record)
            self._current[key] = record
            for promotion_id, promotion in tuple(self._promotions.items()):
                if (
                    promotion.status is PromotionStatus.APPLIED
                    and promotion.to_env == environment
                    and promotion.workflow_id == workflow_id
                    and promotion.snapshot_hash == current.snapshot_hash
                ):
                    self._promotions[promotion_id] = Promotion(
                        id=promotion.id,
                        workflow_id=promotion.workflow_id,
                        from_env=promotion.from_env,
                        to_env=promotion.to_env,
                        snapshot_hash=promotion.snapshot_hash,
                        requested_by=promotion.requested_by,
                        created_at=promotion.created_at,
                        status=PromotionStatus.ROLLED_BACK,
                        approved_by=promotion.approved_by,
                        approved_at=promotion.approved_at,
                        applied_at=promotion.applied_at,
                        rejected_at=promotion.rejected_at,
                        rolled_back_at=timestamp,
                        updated_at=timestamp,
                        notes=promotion.notes,
                        force=promotion.force,
                    )
            return record

    def current_deployment(
        self,
        environment_id: str,
        workflow_id: str,
    ) -> DeploymentRecord | None:
        """Return the current deployment pointer for an environment workflow."""

        environment = validate_environment_id(environment_id)
        with self._lock:
            self._environment(environment)
            return self._current.get((environment, workflow_id))

    def deployment_history(
        self,
        environment_id: str | None = None,
        workflow_id: str | None = None,
    ) -> tuple[DeploymentRecord, ...]:
        """Return deployment records sorted by deployment time."""

        with self._lock:
            records: list[DeploymentRecord] = []
            for (env, wf), history in self._deployments.items():
                if environment_id is not None and env != validate_environment_id(environment_id):
                    continue
                if workflow_id is not None and wf != workflow_id:
                    continue
                records.extend(history)
        records.sort(key=lambda item: (item.deployed_at, item.environment, item.workflow_id))
        return tuple(records)

    def history(
        self,
        workflow_id: str | None = None,
        environment: str | None = None,
    ) -> tuple[Promotion, ...]:
        """List promotion history filtered by workflow and/or environment."""

        normalized_env = (
            validate_environment_id(environment) if environment is not None else None
        )
        with self._lock:
            promotions = [
                promotion
                for promotion in self._promotions.values()
                if (workflow_id is None or promotion.workflow_id == workflow_id)
                and (
                    normalized_env is None
                    or promotion.from_env == normalized_env
                    or promotion.to_env == normalized_env
                )
            ]
        promotions.sort(key=lambda item: item.created_at)
        return tuple(promotions)

    list_promotions = history

    def diff_preview(
        self,
        snapshot_hash: str,
        environment_id: str,
        *,
        max_value_length: int = 80,
    ) -> tuple[DiffEntry, ...]:
        """Diff a candidate snapshot against content currently deployed in an env."""

        environment = self._environment(environment_id).id
        candidate = self.get_snapshot(snapshot_hash)
        current = self.current_deployment(environment, candidate.workflow_id)
        if current is not None and current.snapshot_hash == candidate.content_hash:
            return ()
        before: Mapping[str, Any] = (
            self.get_snapshot(current.snapshot_hash).content if current is not None else {}
        )
        return structural_diff(before, candidate.content, max_value_length=max_value_length)

    def snapshot_content(self, snapshot_hash: str) -> dict[str, Any]:
        """Return a mutable copy of snapshot content."""

        return thaw_json(self.get_snapshot(snapshot_hash).content)

    def purge_environment(self, environment_id: str) -> int:
        """Remove deployment pointers/history for an environment."""

        normalized = validate_environment_id(environment_id)
        with self._lock:
            keys = [key for key in self._deployments if key[0] == normalized]
            removed = 0
            for key in keys:
                removed += len(self._deployments.pop(key, ()))
                self._current.pop(key, None)
            return removed

    def purge_workflow(self, workflow_id: str) -> int:
        """Remove deployment pointers/history for a workflow across environments."""

        with self._lock:
            keys = [key for key in self._deployments if key[1] == workflow_id]
            removed = 0
            for key in keys:
                removed += len(self._deployments.pop(key, ()))
                self._current.pop(key, None)
            return removed

    def purge_promotions(self, environment_id: str) -> int:
        """Remove promotions that reference a deleted environment."""

        normalized = validate_environment_id(environment_id)
        with self._lock:
            ids = [
                identifier
                for identifier, promotion in self._promotions.items()
                if promotion.from_env == normalized or promotion.to_env == normalized
            ]
            for identifier in ids:
                self._promotions.pop(identifier, None)
            return len(ids)

    def set_current_deployment(
        self,
        environment_id: str,
        workflow_id: str,
        snapshot_hash: str,
    ) -> DeploymentRecord:
        """Point an environment workflow at an already-recorded deployment."""

        environment = validate_environment_id(environment_id)
        digest = validate_sha256(snapshot_hash, field_name="snapshot_hash")
        with self._lock:
            history = self._deployments.get((environment, workflow_id), ())
            for record in reversed(history):
                if record.snapshot_hash == digest:
                    self._current[(environment, workflow_id)] = record
                    return record
        raise DeploymentNotFoundError(environment, workflow_id)

    def clear(self) -> None:
        """Remove all snapshots, promotions, and deployment state."""

        with self._lock:
            self._snapshots.clear()
            self._promotions.clear()
            self._deployments.clear()
            self._current.clear()


__all__ = [
    "DEFAULT_TIER_RANKS",
    "DiffChange",
    "DiffEntry",
    "PromotionService",
    "structural_diff",
]
