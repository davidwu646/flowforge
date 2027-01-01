"""Facade for environment CRUD, variables, promotions, state, and audit logs."""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from threading import RLock
from types import MappingProxyType
from typing import Any

from ._state import (
    STATE_FORMAT,
    STATE_VERSION,
    ImportResult,
    parse_exported_state,
)
from .drift import DriftDetector, DriftReport
from .errors import (
    EnvironmentAlreadyExistsError,
    EnvironmentInUseError,
    EnvironmentValidationError,
    SnapshotNotFoundError,
    StateImportError,
    UnknownEnvironmentError,
)
from .models import (
    DeploymentRecord,
    EnvVariable,
    Environment,
    EnvironmentTier,
    Promotion,
    PromotionStatus,
    ProtectionLevel,
    WorkflowSnapshot,
    coerce_protection_level,
    coerce_tier,
    default_protection_level,
    format_utc,
    utc_now,
    validate_environment_id,
)
from .promotion import DiffEntry, PromotionService
from .variables import VariableDiff, VariableStore

AuditListener = Callable[["AuditEntry"], None]


@dataclass(frozen=True, slots=True)
class AuditEntry:
    """One immutable environment-management audit event."""

    sequence: int
    timestamp: datetime
    actor: str
    operation: str
    environment: str | None = None
    workflow_id: str | None = None
    details: Mapping[str, Any] = MappingProxyType({})

    def to_dict(self) -> dict[str, Any]:
        return {
            "sequence": self.sequence,
            "timestamp": format_utc(self.timestamp),
            "actor": self.actor,
            "operation": self.operation,
            "environment": self.environment,
            "workflow_id": self.workflow_id,
            "details": dict(self.details),
        }


def _validate_actor(actor: object, *, field_name: str = "actor") -> str:
    if not isinstance(actor, str) or not actor.strip() or len(actor) > 128:
        raise EnvironmentValidationError(
            f"{field_name} must be a non-empty string",
            details={"field": field_name},
        )
    if any(ord(char) < 32 for char in actor):
        raise EnvironmentValidationError(
            f"{field_name} contains control characters",
            details={"field": field_name},
        )
    return actor


def _validate_environment_name(name: object) -> str:
    if not isinstance(name, str) or not name.strip() or len(name) > 128:
        raise EnvironmentValidationError(
            "environment name must be a non-empty string",
            details={"field": "name"},
        )
    if "\x00" in name or any(ord(char) < 32 and char not in "\n\t" for char in name):
        raise EnvironmentValidationError(
            "environment name contains control characters",
            details={"field": "name"},
        )
    return name


def _validate_description(description: object) -> str:
    if not isinstance(description, str) or len(description) > 1024:
        raise EnvironmentValidationError(
            "description must be a string of at most 1024 characters",
            details={"field": "description"},
        )
    if "\x00" in description:
        raise EnvironmentValidationError(
            "description must not contain NUL characters",
            details={"field": "description"},
        )
    return description


class EnvironmentService:
    """High-level facade for environment, variable, and promotion management."""

    def __init__(
        self,
        *,
        clock: object | None = None,
        enforce_tier_order: bool = True,
        tier_ranks: Mapping[EnvironmentTier | str, int] | None = None,
        audit_listener: AuditListener | None = None,
        seed_defaults: bool = False,
    ) -> None:
        self._lock = RLock()
        self._clock = clock
        self._variables = VariableStore(clock=clock)
        self._promotions = PromotionService(
            variable_store=self._variables,
            clock=clock,
            enforce_tier_order=enforce_tier_order,
            tier_ranks=tier_ranks,
        )
        self._audit: list[AuditEntry] = []
        self._audit_listener = audit_listener
        if seed_defaults:
            self._seed_default_environments()

    def _now(self) -> datetime:
        return utc_now(self._clock)

    def _seed_default_environments(self) -> None:
        timestamp = self._now()
        defaults = (
            Environment(
                id="dev",
                name="Development",
                tier=EnvironmentTier.DEV,
                protection_level=ProtectionLevel.NONE,
                created_at=timestamp,
                description="Development environment",
                parent_id=None,
            ),
            Environment(
                id="staging",
                name="Staging",
                tier=EnvironmentTier.STAGING,
                protection_level=ProtectionLevel.STANDARD,
                created_at=timestamp,
                description="Staging environment",
                parent_id="dev",
            ),
            Environment(
                id="prod",
                name="Production",
                tier=EnvironmentTier.PROD,
                protection_level=ProtectionLevel.STRICT,
                created_at=timestamp,
                description="Production environment",
                parent_id="staging",
            ),
        )
        for environment in defaults:
            self._variables.register_environment(environment)
            self._promotions.register_environment(environment)
            self._record(
                actor="system",
                operation="environment.seeded",
                environment=environment.id,
                details={"tier": environment.tier.value},
                timestamp=timestamp,
            )

    def _record(
        self,
        *,
        actor: str,
        operation: str,
        environment: str | None = None,
        workflow_id: str | None = None,
        details: Mapping[str, Any] | None = None,
        timestamp: datetime | None = None,
    ) -> AuditEntry:
        with self._lock:
            entry = AuditEntry(
                sequence=len(self._audit) + 1,
                timestamp=timestamp or self._now(),
                actor=actor,
                operation=operation,
                environment=environment,
                workflow_id=workflow_id,
                details=MappingProxyType(dict(details or {})),
            )
            self._audit.append(entry)
        listener = self._audit_listener
        if listener is not None:
            listener(entry)
        return entry

    def audit_log(
        self,
        *,
        actor: str | None = None,
        operation: str | None = None,
        environment: str | None = None,
    ) -> tuple[AuditEntry, ...]:
        """Return audit entries in append order with optional filters."""

        with self._lock:
            entries = tuple(self._audit)
        return tuple(
            entry
            for entry in entries
            if (actor is None or entry.actor == actor)
            and (operation is None or entry.operation == operation)
            and (environment is None or entry.environment == environment)
        )

    @property
    def variable_store(self) -> VariableStore:
        return self._variables

    @property
    def promotion_service(self) -> PromotionService:
        return self._promotions

    def create_environment(
        self,
        environment_id: str,
        name: str,
        *,
        tier: EnvironmentTier | str = EnvironmentTier.CUSTOM,
        protection_level: ProtectionLevel | str | None = None,
        description: str = "",
        parent_id: str | None = None,
        actor: str = "system",
    ) -> Environment:
        """Create a new environment with default protection for its tier."""

        normalized_id = validate_environment_id(environment_id)
        validated_name = _validate_environment_name(name)
        resolved_tier = coerce_tier(tier)
        resolved_protection = (
            default_protection_level(resolved_tier)
            if protection_level is None
            else coerce_protection_level(protection_level)
        )
        validated_description = _validate_description(description)
        validated_actor = _validate_actor(actor)
        with self._lock:
            if normalized_id in {env.id for env in self._variables.environments()}:
                raise EnvironmentAlreadyExistsError(normalized_id)
            if parent_id is not None:
                normalized_parent = validate_environment_id(parent_id)
                if normalized_parent == normalized_id:
                    raise EnvironmentValidationError(
                        "environment cannot be its own parent",
                        details={"environment": normalized_id},
                    )
                self._variables.environment(normalized_parent)
            environment = Environment(
                id=normalized_id,
                name=validated_name,
                tier=resolved_tier,
                protection_level=resolved_protection,
                created_at=self._now(),
                description=validated_description,
                parent_id=parent_id,
            )
            self._variables.register_environment(environment)
            self._promotions.register_environment(environment)
        self._record(
            actor=validated_actor,
            operation="environment.created",
            environment=environment.id,
            details={
                "tier": environment.tier.value,
                "protection_level": environment.protection_level.value,
                "parent_id": environment.parent_id,
            },
        )
        return environment

    def get_environment(self, environment_id: str) -> Environment:
        return self._variables.environment(environment_id)

    def list_environments(
        self,
        *,
        tier: EnvironmentTier | str | None = None,
    ) -> tuple[Environment, ...]:
        environments = self._variables.environments()
        if tier is None:
            return environments
        resolved = coerce_tier(tier)
        return tuple(env for env in environments if env.tier is resolved)

    def update_environment(
        self,
        environment_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        protection_level: ProtectionLevel | str | None = None,
        parent_id: str | None = None,
        clear_parent: bool = False,
        actor: str = "system",
    ) -> Environment:
        """Update mutable environment metadata and optionally reparent it."""

        normalized_id = validate_environment_id(environment_id)
        validated_actor = _validate_actor(actor)
        with self._lock:
            existing = self._variables.environment(normalized_id)
            if clear_parent:
                new_parent = None
            elif parent_id is not None:
                new_parent = self._variables.set_parent(normalized_id, parent_id).parent_id
            else:
                new_parent = existing.parent_id
            updated = Environment(
                id=existing.id,
                name=existing.name if name is None else _validate_environment_name(name),
                tier=existing.tier,
                protection_level=(
                    existing.protection_level
                    if protection_level is None
                    else coerce_protection_level(protection_level)
                ),
                created_at=existing.created_at,
                description=(
                    existing.description
                    if description is None
                    else _validate_description(description)
                ),
                parent_id=new_parent,
            )
            self._variables.register_environment(updated)
            self._promotions.register_environment(updated)
        self._record(
            actor=validated_actor,
            operation="environment.updated",
            environment=normalized_id,
            details={"fields": sorted(
                field
                for field, value in (
                    ("name", name),
                    ("description", description),
                    ("protection_level", protection_level),
                    ("parent_id", parent_id),
                )
                if value is not None
            )},
        )
        return updated

    def set_parent(
        self,
        environment_id: str,
        parent_id: str | None,
        *,
        actor: str = "system",
    ) -> Environment:
        """Set or clear an environment's variable inheritance parent."""

        return self.update_environment(
            environment_id,
            parent_id=parent_id,
            clear_parent=parent_id is None,
            actor=actor,
        )

    def delete_environment(
        self,
        environment_id: str,
        *,
        force: bool = False,
        actor: str = "system",
    ) -> bool:
        """Delete an environment; force removes its deployments and references."""

        normalized_id = validate_environment_id(environment_id)
        validated_actor = _validate_actor(actor)
        if not isinstance(force, bool):
            raise EnvironmentValidationError(
                "force must be a boolean",
                details={"field": "force"},
            )
        with self._lock:
            environment = self._variables.environment(normalized_id)
            history = self._promotions.deployment_history(environment_id=normalized_id)
            promotions = [
                promotion
                for promotion in self._promotions.history()
                if promotion.from_env == normalized_id or promotion.to_env == normalized_id
            ]
            child_ids = [
                item.id
                for item in self._variables.environments()
                if item.parent_id == normalized_id
            ]
            if not force:
                if history or promotions or child_ids:
                    reason_parts = []
                    references: list[str] = []
                    if history:
                        reason_parts.append(f"{len(history)} deployment(s)")
                        references.extend(
                            f"{record.workflow_id}@{record.snapshot_hash[:12]}"
                            for record in history
                        )
                    if promotions:
                        reason_parts.append(f"{len(promotions)} promotion(s)")
                        references.extend(promotion.id for promotion in promotions)
                    if child_ids:
                        reason_parts.append("child environments")
                        references.extend(child_ids)
                    raise EnvironmentInUseError(
                        normalized_id,
                        reason=", ".join(reason_parts),
                        references=references,
                    )
            removed_deployments = self._promotions.purge_environment(normalized_id)
            removed_promotions = self._promotions.purge_promotions(normalized_id)
            if force:
                for child_id in child_ids:
                    child = self._variables.environment(child_id)
                    self._variables.register_environment(
                        Environment(
                            id=child.id,
                            name=child.name,
                            tier=child.tier,
                            protection_level=child.protection_level,
                            created_at=child.created_at,
                            description=child.description,
                            parent_id=None,
                        )
                    )
            self._variables.unregister_environment(normalized_id)
        self._record(
            actor=validated_actor,
            operation="environment.deleted",
            environment=normalized_id,
            details={
                "force": force,
                "removed_deployments": removed_deployments,
                "removed_promotions": removed_promotions,
                "tier": environment.tier.value,
            },
        )
        return True

    def set_variable(
        self,
        environment_id: str,
        key: str,
        value: str,
        *,
        secret: bool = False,
        actor: str,
    ) -> EnvVariable:
        """Set an environment variable and record an audit entry."""

        validated_actor = _validate_actor(actor)
        variable = self._variables.set(
            environment_id,
            key,
            value,
            secret=secret,
            updated_by=validated_actor,
        )
        self._record(
            actor=validated_actor,
            operation="variable.set",
            environment=environment_id,
            details={"key": variable.key, "secret": variable.secret},
        )
        return variable

    def get_variable(self, environment_id: str, key: str) -> EnvVariable | None:
        return self._variables.get(environment_id, key)

    def delete_variable(
        self,
        environment_id: str,
        key: str,
        *,
        actor: str = "system",
    ) -> bool:
        validated_actor = _validate_actor(actor)
        deleted = self._variables.delete(environment_id, key)
        if deleted:
            self._record(
                actor=validated_actor,
                operation="variable.deleted",
                environment=environment_id,
                details={"key": key},
            )
        return deleted

    def resolve_variable(self, environment_id: str, key: str) -> str:
        return self._variables.resolve(key, environment_id)

    def resolve_variables(self, environment_id: str) -> dict[str, str]:
        return self._variables.resolve_all_values(environment_id)

    def diff_variables(self, left_env: str, right_env: str) -> VariableDiff:
        return self._variables.diff(left_env, right_env)

    def set_required_variables(
        self,
        environment_id: str,
        keys: Iterable[str],
        *,
        actor: str = "system",
    ) -> tuple[str, ...]:
        validated_actor = _validate_actor(actor)
        required = self._variables.set_required(environment_id, keys)
        self._record(
            actor=validated_actor,
            operation="variable.required_updated",
            environment=environment_id,
            details={"required": list(required)},
        )
        return required

    def create_snapshot(
        self,
        workflow_id: str,
        version: str,
        content: Mapping[str, Any],
        *,
        actor: str,
        source_environment: str | None = None,
    ) -> WorkflowSnapshot:
        validated_actor = _validate_actor(actor)
        snapshot = self._promotions.create_snapshot(
            workflow_id,
            version,
            content,
            created_by=validated_actor,
            source_environment=source_environment,
        )
        self._record(
            actor=validated_actor,
            operation="snapshot.created",
            environment=source_environment,
            workflow_id=workflow_id,
            details={
                "version": version,
                "content_hash": snapshot.content_hash,
            },
        )
        return snapshot

    def request_promotion(
        self,
        workflow_id: str,
        from_env: str,
        to_env: str,
        snapshot_hash: str,
        *,
        actor: str,
        notes: str = "",
        force: bool = False,
    ) -> Promotion:
        promotion = self._promotions.request_promotion(
            workflow_id,
            from_env,
            to_env,
            snapshot_hash,
            actor,
            notes=notes,
            force=force,
        )
        self._record(
            actor=actor,
            operation="promotion.requested",
            environment=to_env,
            workflow_id=workflow_id,
            details={
                "promotion_id": promotion.id,
                "from_env": from_env,
                "to_env": to_env,
                "snapshot_hash": snapshot_hash,
                "force": force,
            },
        )
        return promotion

    def approve_promotion(
        self,
        promotion_id: str,
        *,
        actor: str,
        notes: str | None = None,
    ) -> Promotion:
        promotion = self._promotions.approve(promotion_id, actor, notes=notes)
        self._record(
            actor=actor,
            operation="promotion.approved",
            environment=promotion.to_env,
            workflow_id=promotion.workflow_id,
            details={"promotion_id": promotion.id},
        )
        return promotion

    def reject_promotion(
        self,
        promotion_id: str,
        *,
        actor: str,
        notes: str | None = None,
    ) -> Promotion:
        promotion = self._promotions.reject(promotion_id, actor, notes=notes)
        self._record(
            actor=actor,
            operation="promotion.rejected",
            environment=promotion.to_env,
            workflow_id=promotion.workflow_id,
            details={"promotion_id": promotion.id},
        )
        return promotion

    def apply_promotion(
        self,
        promotion_id: str,
        *,
        actor: str,
        force: bool = False,
    ) -> Promotion:
        promotion = self._promotions.apply(promotion_id, actor, force=force)
        self._record(
            actor=actor,
            operation="promotion.applied",
            environment=promotion.to_env,
            workflow_id=promotion.workflow_id,
            details={
                "promotion_id": promotion.id,
                "snapshot_hash": promotion.snapshot_hash,
            },
        )
        return promotion

    def rollback_deployment(
        self,
        environment_id: str,
        workflow_id: str,
        *,
        actor: str,
        to_hash: str | None = None,
    ) -> DeploymentRecord:
        record = self._promotions.rollback(
            environment_id,
            workflow_id,
            actor,
            to_hash=to_hash,
        )
        self._record(
            actor=actor,
            operation="deployment.rolled_back",
            environment=environment_id,
            workflow_id=workflow_id,
            details={
                "snapshot_hash": record.snapshot_hash,
                "previous_hash": record.previous_hash,
            },
        )
        return record

    def record_deployment(
        self,
        environment_id: str,
        workflow_id: str,
        snapshot_hash: str,
        *,
        actor: str,
    ) -> DeploymentRecord:
        """Record a direct deployment (for bootstrap or external imports)."""

        validated_actor = _validate_actor(actor)
        self._variables.environment(environment_id)
        snapshot = self._promotions.get_snapshot(snapshot_hash)
        if snapshot.workflow_id != workflow_id:
            raise EnvironmentValidationError(
                "snapshot does not belong to the workflow",
                details={
                    "workflow_id": workflow_id,
                    "snapshot_workflow_id": snapshot.workflow_id,
                },
            )
        current = self._promotions.current_deployment(environment_id, workflow_id)
        record = DeploymentRecord(
            environment=environment_id,
            workflow_id=workflow_id,
            snapshot_hash=snapshot_hash,
            deployed_at=self._now(),
            deployed_by=validated_actor,
            previous_hash=current.snapshot_hash if current else None,
        )
        self._promotions.record_deployment(record)
        self._record(
            actor=validated_actor,
            operation="deployment.recorded",
            environment=environment_id,
            workflow_id=workflow_id,
            details={"snapshot_hash": snapshot_hash},
        )
        return record

    def current_deployment(
        self,
        environment_id: str,
        workflow_id: str,
    ) -> DeploymentRecord | None:
        return self._promotions.current_deployment(environment_id, workflow_id)

    def deployment_history(
        self,
        *,
        environment_id: str | None = None,
        workflow_id: str | None = None,
    ) -> tuple[DeploymentRecord, ...]:
        return self._promotions.deployment_history(environment_id, workflow_id)

    def promotion_history(
        self,
        *,
        workflow_id: str | None = None,
        environment: str | None = None,
    ) -> tuple[Promotion, ...]:
        return self._promotions.history(workflow_id, environment)

    def diff_preview(
        self,
        snapshot_hash: str,
        environment_id: str,
        *,
        max_value_length: int = 80,
    ) -> tuple[DiffEntry, ...]:
        return self._promotions.diff_preview(
            snapshot_hash,
            environment_id,
            max_value_length=max_value_length,
        )

    def detect_drift(
        self,
        observed: Mapping[str, Any],
        *,
        ignore_rules: Iterable[str] = (),
    ) -> DriftReport:
        """Compare current desired state with an observed mapping."""

        deployments: dict[str, dict[str, str]] = {}
        tiers: dict[str, EnvironmentTier] = {}
        for environment in self._variables.environments():
            tiers[environment.id] = environment.tier
            workflows: dict[str, str] = {}
            for record in self._promotions.deployment_history(environment_id=environment.id):
                if self._promotions.current_deployment(environment.id, record.workflow_id) == record:
                    workflows[record.workflow_id] = record.snapshot_hash
            deployments[environment.id] = workflows
        desired = DriftDetector(self._variables).desired_state(
            deployments,
            environment_tiers=tiers,
        )
        return DriftDetector(
            self._variables,
            ignore_rules=tuple(ignore_rules),
            clock=self._clock,
        ).detect(desired, observed)

    def export_state(self) -> dict[str, Any]:
        """Export a JSON-compatible state document without secret values."""

        environments = self._variables.environments()
        variables: dict[str, Any] = {}
        for environment in environments:
            variables[environment.id] = self._variables.as_dict(environment.id)
        deployments = self._promotions.deployment_history()
        current: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for record in deployments:
            pointer = self._promotions.current_deployment(
                record.environment,
                record.workflow_id,
            )
            if pointer is not None and pointer is record and (record.environment, record.workflow_id) not in seen:
                seen.add((record.environment, record.workflow_id))
                current.append(pointer.to_dict())
        return {
            "format": STATE_FORMAT,
            "version": STATE_VERSION,
            "exported_at": format_utc(self._now()),
            "environments": [environment.to_dict() for environment in environments],
            "variables": variables,
            "snapshots": [snapshot.to_dict() for snapshot in self._promotions.list_snapshots()],
            "deployments": [record.to_dict() for record in deployments],
            "current_deployments": current,
            "promotions": [promotion.to_dict() for promotion in self._promotions.history()],
        }

    def export_state_json(self) -> str:
        """Serialize :meth:`export_state` as canonical JSON text."""

        return json.dumps(self.export_state(), sort_keys=True, ensure_ascii=False)

    def import_state(
        self,
        payload: Mapping[str, Any] | str,
        *,
        replace: bool = False,
        actor: str = "system",
    ) -> ImportResult:
        """Import state; exported secrets require re-entry and stay masked."""

        validated_actor = _validate_actor(actor)
        if not isinstance(replace, bool):
            raise EnvironmentValidationError(
                "replace must be a boolean",
                details={"field": "replace"},
            )
        if isinstance(payload, str):
            try:
                document = json.loads(payload)
            except json.JSONDecodeError as exc:
                raise StateImportError(
                    "State payload is not valid JSON",
                    details={"error": str(exc)},
                ) from exc
        elif isinstance(payload, Mapping):
            document = payload
        else:
            raise StateImportError(
                "State payload must be a mapping or JSON string",
                details={"value_type": type(payload).__name__},
            )
        if not isinstance(document, Mapping):
            raise StateImportError("State payload root must be an object")
        parsed = parse_exported_state(document)
        with self._lock:
            if replace:
                for environment in self._variables.environments():
                    self._promotions.purge_environment(environment.id)
                    self._promotions.purge_promotions(environment.id)
                    self._variables.unregister_environment(environment.id)
                self._promotions.clear()
            for environment in parsed["environments"]:
                self._variables.register_environment(environment)
                self._promotions.register_environment(environment)
            variable_count = 0
            for environment_id, (required, entries) in parsed["variables"].items():
                self._variables.register_environment(
                    self._variables.environment(environment_id)
                )
                self._variables.set_required(environment_id, required)
                if replace:
                    self._variables.replace_environment_variables(
                        environment_id,
                        entries.values(),
                    )
                else:
                    for entry in entries.values():
                        self._variables.set_variable(environment_id, entry)
                variable_count += len(entries)
            for snapshot in parsed["snapshots"]:
                self._promotions.register_snapshot(snapshot)
            for record in parsed["deployments"]:
                if record.environment in {env.id for env in self._variables.environments()}:
                    self._promotions.record_deployment(record)
            for pointer in parsed["current_deployments"]:
                if pointer.environment in {env.id for env in self._variables.environments()}:
                    try:
                        self._promotions.set_current_deployment(
                            pointer.environment,
                            pointer.workflow_id,
                            pointer.snapshot_hash,
                        )
                    except Exception:
                        pass
            for promotion in parsed["promotions"]:
                self._promotions.register_promotion(promotion)
        result = ImportResult(
            environments=len(parsed["environments"]),
            variables=variable_count,
            snapshots=len(parsed["snapshots"]),
            deployments=len(parsed["deployments"]),
            promotions=len(parsed["promotions"]),
            secrets_needing_reentry=parsed["secret_paths"],
            replaced=replace,
        )
        self._record(
            actor=validated_actor,
            operation="state.imported",
            details={
                "replace": replace,
                "environments": result.environments,
                "variables": result.variables,
                "secrets_needing_reentry": len(result.secrets_needing_reentry),
            },
        )
        return result

    def import_state_json(
        self,
        payload: str,
        *,
        replace: bool = False,
        actor: str = "system",
    ) -> ImportResult:
        """Import state from JSON text."""

        return self.import_state(payload, replace=replace, actor=actor)

    def set_variable_from_reentry(
        self,
        environment_id: str,
        key: str,
        value: str,
        *,
        actor: str,
    ) -> EnvVariable:
        """Re-enter a secret value after import, clearing needs_reentry."""

        return self.set_variable(
            environment_id,
            key,
            value,
            secret=True,
            actor=actor,
        )


__all__ = ["AuditEntry", "AuditListener", "EnvironmentService"]
