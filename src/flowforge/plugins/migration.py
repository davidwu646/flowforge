"""Plugin state and configuration migration chains with rollback safety."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from typing import Any, TypeAlias

from .errors import PluginConflictError, PluginError


MigrationFunction: TypeAlias = Callable[[dict[str, Any]], dict[str, Any]]
"""Callable that upgrades one plugin state dictionary by one version."""


class PluginMigrationError(PluginError, ValueError):
    """Base class for plugin migration validation and execution failures."""

    code = "PLUGIN_MIGRATION_ERROR"

    def __init__(
        self,
        message: str,
        *,
        plugin: str | None = None,
        field: str | None = None,
        reason: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        """Initialize a structured migration error with optional field context."""

        self.plugin = self.plugin_name = plugin
        self.field = field
        self.reason = reason
        merged = dict(details) if details is not None else {}
        if plugin is not None:
            merged.setdefault("plugin", plugin)
        if field is not None:
            merged["field"] = field
        if reason is not None:
            merged["reason"] = reason
        super().__init__(message, details=merged)


class PluginMigrationConflictError(PluginMigrationError, PluginConflictError):
    """Raised when a plugin already has a migration from the same version."""

    code = "PLUGIN_MIGRATION_CONFLICT"

    def __init__(self, plugin: str, from_version: int) -> None:
        """Initialize a duplicate-version migration conflict."""

        self.plugin = self.plugin_name = self.name = plugin
        self.from_version = from_version
        self.field = "from_version"
        self.reason = "duplicate_migration"
        PluginError.__init__(
            self,
            f"Plugin {plugin!r} already has a migration from version {from_version}",
            details={"plugin": plugin, "from_version": from_version,
                     "reason": "duplicate_migration"},
        )


class PluginMigrationPathError(PluginMigrationError):
    """Base class for migration path direction and gap failures."""

    code = "PLUGIN_MIGRATION_PATH_ERROR"


class PluginMigrationDowngradeError(PluginMigrationPathError):
    """Raised when a migration requests an older target version."""

    code = "PLUGIN_MIGRATION_DOWNGRADE"

    def __init__(self, plugin: str, current: int, target: int) -> None:
        """Initialize a downgrade rejection with source and target versions."""

        self.current = self.current_version = current
        self.target = self.target_version = target
        super().__init__(
            (
                f"Plugin {plugin!r} cannot migrate from version {current} to "
                f"{target}: only upgrades are supported"
            ),
            plugin=plugin,
            reason="downgrade_not_supported",
            details={"current": current, "target": target, "direction": "downgrade"},
        )


class PluginMigrationGapError(PluginMigrationPathError):
    """Raised when one or more consecutive migration steps are missing."""

    code = "PLUGIN_MIGRATION_GAP"

    def __init__(
        self,
        plugin: str,
        current: int,
        target: int,
        missing_versions: Sequence[int],
    ) -> None:
        """Initialize a missing-path error listing absent migration steps."""

        missing = tuple(missing_versions)
        missing_edges = tuple((version, version + 1) for version in missing)
        missing_steps = tuple(f"{start}->{end}" for start, end in missing_edges)
        self.current = self.current_version = current
        self.target = self.target_version = target
        self.missing_versions = missing
        self.missing_edges = missing_edges
        self.missing_steps = missing_steps
        rendered = ", ".join(missing_steps) if missing_steps else "unknown"
        super().__init__(
            (
                f"Plugin {plugin!r} has no migration path from version {current} "
                f"to {target}; missing steps: {rendered}"
            ),
            plugin=plugin,
            reason="missing_migration_path",
            details={
                "current": current, "target": target,
                "missing_versions": list(missing),
                "missing_edges": [list(edge) for edge in missing_edges],
                "missing_steps": list(missing_steps),
            },
        )


class PluginMigrationExecutionError(PluginMigrationError):
    """Raised when a migration step raises or returns an invalid value."""

    code = "PLUGIN_MIGRATION_EXECUTION_ERROR"

    def __init__(
        self,
        plugin: str,
        current: int,
        target: int,
        failed_step: PluginMigration,
        completed_steps: Sequence[PluginMigration],
        state: Mapping[str, Any],
        *,
        cause: BaseException | None = None,
        reason: str = "migration_failed",
        output_type: str | None = None,
    ) -> None:
        """Initialize a rolled-back failure carrying step and state context."""

        completed = tuple(completed_steps)
        rolled_back_state = deepcopy(dict(state))
        self.current = self.current_version = current
        self.target = self.target_version = target
        self.failed_step = failed_step
        self.completed_steps = completed
        self.state = self.rolled_back_state = self.original_state = rolled_back_state
        self.cause = cause
        self.error_type = type(cause).__name__ if cause is not None else None
        if cause is not None:
            message_detail = str(cause)
        elif output_type is not None:
            message_detail = f"returned {output_type}, expected dict"
        else:
            message_detail = reason
        details: dict[str, Any] = {
            "current": current,
            "target": target,
            "failed_step": failed_step.label,
            "failed_from_version": failed_step.from_version,
            "failed_to_version": failed_step.to_version,
            "completed_steps": [step.label for step in completed],
            "rolled_back_state": rolled_back_state,
            "state": rolled_back_state,
        }
        if self.error_type is not None:
            details["error_type"] = self.error_type
        if output_type is not None:
            details["output_type"] = output_type
        super().__init__(
            (
                f"Plugin {plugin!r} migration failed at step {failed_step.label} "
                f"after {len(completed)} completed step(s): {message_detail}"
            ),
            plugin=plugin,
            reason=reason,
            details=details,
        )


def _validate_plugin(plugin: object) -> str:
    """Validate a plugin identifier for migration operations."""

    if not isinstance(plugin, str):
        raise PluginMigrationError(
            f"Plugin name must be a string, got {type(plugin).__name__}",
                field="plugin", reason="invalid_type",
            details={"value_type": type(plugin).__name__},
        )
    if not plugin.strip():
        raise PluginMigrationError(
            "Plugin name must be non-empty",
                field="plugin", reason="empty",
            details={"value": plugin},
        )
    return plugin


def _validate_version(value: object, *, field: str) -> int:
    """Validate a non-negative integer migration version."""

    if isinstance(value, bool) or not isinstance(value, int):
        raise PluginMigrationError(
            f"{field} must be an integer, got {type(value).__name__}",
            field=field, reason="invalid_type",
            details={"value_type": type(value).__name__},
        )
    if value < 0:
        raise PluginMigrationError(
            f"{field} must be non-negative, got {value}",
            field=field, reason="negative_version",
            details={"value": value},
        )
    return value


def _copy_state(state: object) -> dict[str, Any]:
    """Return an isolated deep copy of a mapping state snapshot."""

    if not isinstance(state, Mapping):
        raise PluginMigrationError(
            f"State must be a mapping, got {type(state).__name__}",
            field="state", reason="invalid_type",
            details={"value_type": type(state).__name__},
        )
    try:
        copied = deepcopy(dict(state))
    except Exception as exc:  # pragma: no cover - unusual copy failure
        raise PluginMigrationError(
            f"State could not be copied: {exc}",
            field="state", reason="copy_failed",
            details={"error_type": type(exc).__name__},
        ) from exc
    return copied


@dataclass(frozen=True, slots=True, init=False)
class PluginMigration:
    """One single-step migration from ``from_version`` to the next version.

    The callable receives a deep copy of the current state and must return a
    new dictionary. ``to_version`` is validated to equal ``from_version + 1``.

    Args:
        plugin: Plugin identifier that owns the migration.
        from_version: Non-negative integer source version.
        to_version: Destination version, which must equal ``from_version + 1``.
        migrate: Callable converting a state dict into a new state dict.
        description: Human-readable migration description.
        plugin_name: Keyword alias for ``plugin``.
        function: Keyword alias for ``migrate``.
    """

    plugin: str
    from_version: int
    to_version: int
    migrate: MigrationFunction
    description: str = ""

    def __init__(
        self,
        plugin: str | None = None,
        from_version: int | None = None,
        to_version: int | None = None,
        migrate: MigrationFunction | None = None,
        description: str = "",
        *,
        plugin_name: str | None = None,
        function: MigrationFunction | None = None,
    ) -> None:
        if plugin is not None and plugin_name is not None:
            raise TypeError("Specify either plugin or plugin_name, not both")
        resolved_plugin = plugin if plugin is not None else plugin_name
        if resolved_plugin is None:
            raise TypeError("PluginMigration requires a plugin name")
        if migrate is not None and function is not None:
            raise TypeError("Specify either migrate or function, not both")
        resolved_migrate = migrate if migrate is not None else function
        if resolved_migrate is None:
            raise TypeError("PluginMigration requires a migration function")

        validated_plugin = _validate_plugin(resolved_plugin)
        validated_from = _validate_version(from_version, field="from_version")
        validated_to = _validate_version(to_version, field="to_version")
        if validated_to != validated_from + 1:
            raise PluginMigrationError(
                (
                    f"Migration for plugin {validated_plugin!r} must advance one "
                    f"version: {validated_from}->{validated_to}"
                ),
                plugin=validated_plugin,
                field="to_version",
                reason="non_consecutive_version",
                details={"from_version": validated_from, "to_version": validated_to,
                         "expected_to_version": validated_from + 1},
            )
        if not callable(resolved_migrate):
            raise PluginMigrationError(
                "Migration function must be callable",
                plugin=validated_plugin,
                field="migrate", reason="invalid_type",
                details={"value_type": type(resolved_migrate).__name__},
            )
        if not isinstance(description, str):
            raise PluginMigrationError(
                "Migration description must be a string",
                plugin=validated_plugin,
                field="description",
                reason="invalid_type",
                details={"value_type": type(description).__name__},
            )
        object.__setattr__(self, "plugin", validated_plugin)
        object.__setattr__(self, "from_version", validated_from)
        object.__setattr__(self, "to_version", validated_to)
        object.__setattr__(self, "migrate", resolved_migrate)
        object.__setattr__(self, "description", description)

    @property
    def plugin_name(self) -> str:
        """Return the owning plugin identifier."""
        return self.plugin

    @property
    def function(self) -> MigrationFunction:
        """Return the migration callable."""
        return self.migrate

    @property
    def label(self) -> str:
        """Return the migration range formatted as ``from->to``."""
        return f"{self.from_version}->{self.to_version}"

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible description of this migration step."""
        return {
            "plugin": self.plugin,
            "from_version": self.from_version,
            "to_version": self.to_version,
            "description": self.description,
        }


@dataclass(frozen=True, slots=True)
class MigrationResult:
    """Structured result of applying a migration plan.

    Attributes:
        plugin: Plugin that was migrated.
        from_version: Starting version.
        to_version: Requested target version.
        steps: Ordered migration steps selected for the operation.
        state: Isolated final state dictionary.
        dry_run: Whether migration callables were skipped.
    """

    plugin: str
    from_version: int
    to_version: int
    steps: list[PluginMigration]
    state: dict[str, Any]
    dry_run: bool = False

    @property
    def final_state(self) -> dict[str, Any]:
        """Return the final state dictionary."""
        return self.state

    @property
    def executed_steps(self) -> list[PluginMigration]:
        """Return executed steps, or an empty list for dry runs."""
        return [] if self.dry_run else list(self.steps)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation of the migration result."""
        return {
            "plugin": self.plugin,
            "from_version": self.from_version,
            "to_version": self.to_version,
            "steps": [step.to_dict() for step in self.steps],
            "state": self.state,
            "dry_run": self.dry_run,
        }


PluginMigrationResult = MigrationResult


class MigrationRegistry:
    """Manage per-plugin migration steps and apply ordered upgrade chains."""

    def __init__(self) -> None:
        """Initialize an empty migration registry."""
        self._migrations: dict[str, dict[int, PluginMigration]] = {}

    def __len__(self) -> int:
        """Return the total number of registered migration steps."""
        return sum(len(items) for items in self._migrations.values())

    def register(self, migration: PluginMigration) -> PluginMigration:
        """Register one migration and return it.

        Raises:
            PluginMigrationError: If ``migration`` is not a migration instance.
            PluginMigrationConflictError: If ``from_version`` is already
                registered for the same plugin.
        """
        if not isinstance(migration, PluginMigration):
            raise PluginMigrationError(
                "Expected a PluginMigration instance",
                field="migration",
                reason="invalid_type",
                details={"value_type": type(migration).__name__},
            )
        items = self._migrations.setdefault(migration.plugin, {})
        if migration.from_version in items:
            raise PluginMigrationConflictError(migration.plugin, migration.from_version)
        items[migration.from_version] = migration
        return migration

    def migrations(self, plugin: str) -> list[PluginMigration]:
        """Return a plugin's migrations ordered by starting version."""
        validated_plugin = _validate_plugin(plugin)
        items = self._migrations.get(validated_plugin, {})
        return [items[version] for version in sorted(items)]

    def plugins(self) -> list[str]:
        """Return registered plugin names in sorted order."""
        return sorted(self._migrations)

    def missing_versions(
        self,
        plugin: str,
        current: int,
        target: int,
    ) -> list[int]:
        """Return missing migration start versions between two versions.

        Raises:
            PluginMigrationDowngradeError: If ``current`` exceeds ``target``.
        """
        validated_plugin = _validate_plugin(plugin)
        validated_current = _validate_version(current, field="current")
        validated_target = _validate_version(target, field="target")
        if validated_current > validated_target:
            raise PluginMigrationDowngradeError(
                validated_plugin, validated_current, validated_target
            )
        items = self._migrations.get(validated_plugin, {})
        return [
            version
            for version in range(validated_current, validated_target)
            if version not in items
        ]

    def detect_gaps(
        self,
        plugin: str,
        current: int,
        target: int,
    ) -> list[int]:
        """Return missing migration start versions between two versions."""
        return self.missing_versions(plugin, current, target)

    def plan(
        self,
        plugin: str,
        current: int,
        target: int,
    ) -> list[PluginMigration]:
        """Return the ordered migration steps between two versions.

        Equal versions produce an empty plan. Downgrades and missing steps are
        reported as structured errors.
        """
        validated_plugin = _validate_plugin(plugin)
        validated_current = _validate_version(current, field="current")
        validated_target = _validate_version(target, field="target")
        if validated_current > validated_target:
            raise PluginMigrationDowngradeError(
                validated_plugin, validated_current, validated_target
            )
        if validated_current == validated_target:
            return []
        missing = self.missing_versions(
            validated_plugin, validated_current, validated_target
        )
        if missing:
            raise PluginMigrationGapError(
                validated_plugin, validated_current, validated_target, missing
            )
        items = self._migrations[validated_plugin]
        return [items[version] for version in range(validated_current, validated_target)]

    def apply(
        self,
        plugin: str,
        state: Mapping[str, Any],
        current: int,
        target: int,
        dry_run: bool = False,
    ) -> MigrationResult:
        """Apply an ordered migration chain to an isolated state copy.

        The caller's state is never modified. Each migration receives its own
        deep copy; the result state is also isolated. A failed or non-dict step
        raises :class:`PluginMigrationExecutionError` containing the original
        state copy, failed step, and completed steps. With ``dry_run=True`` the
        plan is returned without invoking migration callables.
        """
        if not isinstance(dry_run, bool):
            raise PluginMigrationError(
                "dry_run must be a bool",
                plugin=plugin if isinstance(plugin, str) else None,
                field="dry_run",
                reason="invalid_type",
                details={"value_type": type(dry_run).__name__},
            )
        steps = self.plan(plugin, current, target)
        original_state = _copy_state(state)
        if dry_run:
            return MigrationResult(
                plugin=plugin,
                from_version=current,
                to_version=target,
                steps=list(steps),
                state=original_state,
                dry_run=True,
            )

        working_state = original_state
        completed: list[PluginMigration] = []
        for step in steps:
            try:
                output = step.migrate(deepcopy(working_state))
            except Exception as exc:
                raise PluginMigrationExecutionError(
                    plugin, current, target, step, completed, original_state, cause=exc
                ) from exc
            if not isinstance(output, dict):
                raise PluginMigrationExecutionError(
                    plugin,
                    current,
                    target,
                    step,
                    completed,
                    original_state,
                    reason="invalid_return_type",
                    output_type=type(output).__name__,
                )
            try:
                working_state = deepcopy(output)
            except Exception as exc:  # pragma: no cover - unusual copy failure
                raise PluginMigrationExecutionError(
                    plugin,
                    current,
                    target,
                    step,
                    completed,
                    original_state,
                    cause=exc,
                    reason="copy_failed",
                ) from exc
            completed.append(step)

        return MigrationResult(
            plugin=plugin,
            from_version=current,
            to_version=target,
            steps=list(steps),
            state=working_state,
            dry_run=False,
        )


__all__ = [
    "MigrationFunction",
    "MigrationRegistry",
    "MigrationResult",
    "PluginMigration",
    "PluginMigrationConflictError",
    "PluginMigrationDowngradeError",
    "PluginMigrationError",
    "PluginMigrationExecutionError",
    "PluginMigrationGapError",
    "PluginMigrationPathError",
    "PluginMigrationResult",
]
