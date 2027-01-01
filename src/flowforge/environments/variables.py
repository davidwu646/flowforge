"""Environment variable storage with inheritance, secret handling, and diffs."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from threading import RLock
from types import MappingProxyType
from typing import Any

from .errors import (
    RequiredVariableError,
    UnknownEnvironmentError,
    VariableCycleError,
    VariableNotFoundError,
    VariableValidationError,
)
from .models import (
    EnvVariable,
    Environment,
    SECRET_PLACEHOLDER,
    ensure_utc,
    format_utc,
    utc_now,
    validate_environment_id,
    validate_sha256,
    validate_variable_key,
)


@dataclass(frozen=True, slots=True)
class ResolvedVariable:
    """A variable value together with the environment that defines it."""

    key: str
    value: str
    source_environment: str
    secret: bool
    value_hash: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "key", validate_variable_key(self.key))
        object.__setattr__(
            self,
            "source_environment",
            validate_environment_id(self.source_environment),
        )
        object.__setattr__(self, "value_hash", validate_sha256(self.value_hash, field_name="value_hash"))

    def __repr__(self) -> str:
        rendered = repr(SECRET_PLACEHOLDER) if self.secret else repr(self.value)
        return (
            f"ResolvedVariable(key={self.key!r}, value={rendered}, "
            f"source_environment={self.source_environment!r}, secret={self.secret!r})"
        )

    __str__ = __repr__

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "value": SECRET_PLACEHOLDER if self.secret else self.value,
            "source_environment": self.source_environment,
            "secret": self.secret,
            "value_hash": self.value_hash,
        }


@dataclass(frozen=True, slots=True)
class VariableChange:
    """A changed variable between two environments, represented by hashes."""

    key: str
    left_hash: str
    right_hash: str
    left_secret: bool
    right_secret: bool
    left_source: str
    right_source: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "key", validate_variable_key(self.key))
        object.__setattr__(self, "left_hash", validate_sha256(self.left_hash, field_name="left_hash"))
        object.__setattr__(self, "right_hash", validate_sha256(self.right_hash, field_name="right_hash"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "left_hash": self.left_hash,
            "right_hash": self.right_hash,
            "left_secret": self.left_secret,
            "right_secret": self.right_secret,
            "left_source": self.left_source,
            "right_source": self.right_source,
        }


@dataclass(frozen=True, slots=True)
class VariableDiff:
    """Secret-safe diff between two resolved environment views."""

    left_env: str
    right_env: str
    added: Mapping[str, ResolvedVariable]
    removed: Mapping[str, ResolvedVariable]
    changed: Mapping[str, VariableChange]

    @property
    def has_changes(self) -> bool:
        return bool(self.added or self.removed or self.changed)

    def to_dict(self) -> dict[str, Any]:
        return {
            "left_env": self.left_env,
            "right_env": self.right_env,
            "added": {key: item.to_dict() for key, item in self.added.items()},
            "removed": {key: item.to_dict() for key, item in self.removed.items()},
            "changed": {key: item.to_dict() for key, item in self.changed.items()},
        }


class VariableStore:
    """Thread-safe per-environment variable store with parent inheritance."""

    def __init__(
        self,
        environments: Mapping[str, Environment] | None = None,
        *,
        clock: object | None = None,
    ) -> None:
        self._lock = RLock()
        self._clock = clock
        self._environments: dict[str, Environment] = {}
        self._variables: dict[str, dict[str, EnvVariable]] = {}
        self._required: dict[str, tuple[str, ...]] = {}
        for environment_id, environment in (environments or {}).items():
            if environment.id != environment_id:
                raise VariableValidationError(
                    "environment mapping keys must match environment ids",
                    details={"key": environment_id, "environment": environment.id},
                )
            self.register_environment(environment)

    def _now(self) -> datetime:
        return utc_now(self._clock)

    def register_environment(self, environment: Environment) -> None:
        """Register or refresh an environment definition."""

        if not isinstance(environment, Environment):
            raise VariableValidationError(
                "register_environment expects an Environment",
                details={"value_type": type(environment).__name__},
            )
        with self._lock:
            self._environments[environment.id] = environment
            self._variables.setdefault(environment.id, {})
            self._required.setdefault(environment.id, ())

    def unregister_environment(self, environment_id: str) -> None:
        """Remove an environment and its variables from the store."""

        normalized = validate_environment_id(environment_id)
        with self._lock:
            self._environments.pop(normalized, None)
            self._variables.pop(normalized, None)
            self._required.pop(normalized, None)

    def environment(self, environment_id: str) -> Environment:
        normalized = validate_environment_id(environment_id)
        with self._lock:
            environment = self._environments.get(normalized)
        if environment is None:
            raise UnknownEnvironmentError(normalized)
        return environment

    def environments(self) -> tuple[Environment, ...]:
        with self._lock:
            return tuple(
                self._environments[key] for key in sorted(self._environments)
            )

    def chain(self, environment_id: str) -> tuple[str, ...]:
        """Return the environment followed by its parents, rejecting cycles."""

        start = validate_environment_id(environment_id)
        with self._lock:
            current: str | None = start
            path: list[str] = []
            seen: set[str] = set()
            while current is not None:
                if current in seen:
                    cycle_start = path.index(current)
                    raise VariableCycleError(path[cycle_start:] + [current])
                environment = self._environments.get(current)
                if environment is None:
                    raise UnknownEnvironmentError(current)
                seen.add(current)
                path.append(current)
                current = environment.parent_id
        return tuple(path)

    def set_parent(self, environment_id: str, parent_id: str | None) -> Environment:
        """Set or clear an environment's inheritance parent, rejecting cycles."""

        normalized = validate_environment_id(environment_id)
        normalized_parent = (
            None if parent_id is None else validate_environment_id(parent_id)
        )
        with self._lock:
            environment = self.environment(normalized)
            if normalized_parent is not None:
                if normalized_parent == normalized:
                    raise VariableCycleError((normalized, normalized))
                if normalized_parent not in self._environments:
                    raise UnknownEnvironmentError(normalized_parent)
                probe: str | None = normalized_parent
                seen: set[str] = set()
                while probe is not None:
                    if probe == normalized:
                        raise VariableCycleError((normalized, normalized_parent, normalized))
                    if probe in seen:
                        raise VariableCycleError(tuple(seen))
                    seen.add(probe)
                    parent_environment = self._environments.get(probe)
                    probe = parent_environment.parent_id if parent_environment else None
            updated = Environment(
                id=environment.id,
                name=environment.name,
                tier=environment.tier,
                protection_level=environment.protection_level,
                created_at=environment.created_at,
                description=environment.description,
                parent_id=normalized_parent,
            )
            self._environments[normalized] = updated
            return updated

    def set(
        self,
        environment_id: str,
        key: str,
        value: str,
        *,
        secret: bool = False,
        updated_by: str,
        now: datetime | None = None,
    ) -> EnvVariable:
        """Create or replace a variable in one environment."""

        normalized_env = validate_environment_id(environment_id)
        normalized_key = validate_variable_key(key)
        with self._lock:
            self.environment(normalized_env)
            timestamp = ensure_utc(now, field_name="now") if now is not None else self._now()
            variable = EnvVariable(
                key=normalized_key,
                value=value,
                secret=secret,
                updated_at=timestamp,
                updated_by=updated_by,
            )
            self._variables.setdefault(normalized_env, {})[normalized_key] = variable
            return variable

    def set_variable(self, environment_id: str, variable: EnvVariable) -> EnvVariable:
        """Store a pre-built variable (used for imports and re-entry)."""

        normalized_env = validate_environment_id(environment_id)
        if not isinstance(variable, EnvVariable):
            raise VariableValidationError(
                "set_variable expects an EnvVariable",
                details={"value_type": type(variable).__name__},
            )
        with self._lock:
            self.environment(normalized_env)
            self._variables.setdefault(normalized_env, {})[variable.key] = variable
            return variable

    def get(
        self,
        environment_id: str,
        key: str,
        *,
        resolve_inherited: bool = False,
    ) -> EnvVariable | None:
        """Fetch a direct variable, optionally resolving through parents."""

        normalized_env = validate_environment_id(environment_id)
        normalized_key = validate_variable_key(key)
        with self._lock:
            self.chain(normalized_env)
            if resolve_inherited:
                for current in self.chain(normalized_env):
                    variable = self._variables.get(current, {}).get(normalized_key)
                    if variable is not None:
                        return variable
                return None
            return self._variables.get(normalized_env, {}).get(normalized_key)

    def delete(self, environment_id: str, key: str) -> bool:
        """Delete a direct variable; inherited values are not modified."""

        normalized_env = validate_environment_id(environment_id)
        normalized_key = validate_variable_key(key)
        with self._lock:
            self.environment(normalized_env)
            return self._variables.get(normalized_env, {}).pop(normalized_key, None) is not None

    def resolve(self, key: str, environment_id: str) -> str:
        """Resolve a key by walking the environment's parent chain."""

        normalized_key = validate_variable_key(key)
        with self._lock:
            for current in self.chain(environment_id):
                variable = self._variables.get(current, {}).get(normalized_key)
                if variable is not None:
                    if variable.needs_reentry:
                        raise VariableNotFoundError(normalized_key, current)
                    return variable.value
        raise VariableNotFoundError(normalized_key, environment_id)

    def resolve_variable(self, key: str, environment_id: str) -> ResolvedVariable:
        """Resolve a key and include the defining environment metadata."""

        normalized_key = validate_variable_key(key)
        with self._lock:
            for current in self.chain(environment_id):
                variable = self._variables.get(current, {}).get(normalized_key)
                if variable is not None:
                    if variable.needs_reentry:
                        raise VariableNotFoundError(normalized_key, current)
                    return ResolvedVariable(
                        key=normalized_key,
                        value=variable.value,
                        source_environment=current,
                        secret=variable.secret,
                        value_hash=variable.value_hash,
                    )
        raise VariableNotFoundError(normalized_key, environment_id)

    def resolve_all(self, environment_id: str) -> dict[str, ResolvedVariable]:
        """Return the merged view with the defining environment for each key."""

        with self._lock:
            merged: dict[str, ResolvedVariable] = {}
            for current in reversed(self.chain(environment_id)):
                for key, variable in self._variables.get(current, {}).items():
                    if variable.needs_reentry:
                        merged.pop(key, None)
                        continue
                    merged[key] = ResolvedVariable(
                        key=key,
                        value=variable.value,
                        source_environment=current,
                        secret=variable.secret,
                        value_hash=variable.value_hash,
                    )
            return {key: merged[key] for key in sorted(merged)}

    def resolve_all_values(self, environment_id: str) -> dict[str, str]:
        """Return resolved values as a plain key/value mapping."""

        return {
            key: variable.value
            for key, variable in self.resolve_all(environment_id).items()
        }

    def direct_variables(self, environment_id: str) -> dict[str, EnvVariable]:
        """Return a copy of variables defined directly in an environment."""

        normalized_env = validate_environment_id(environment_id)
        with self._lock:
            self.environment(normalized_env)
            variables = self._variables.get(normalized_env, {})
            return {key: variables[key] for key in sorted(variables)}

    def diff(self, left_env: str, right_env: str) -> VariableDiff:
        """Compare resolved views; secrets are compared only by hash."""

        left = validate_environment_id(left_env)
        right = validate_environment_id(right_env)
        left_view = self.resolve_all(left)
        right_view = self.resolve_all(right)
        added = {
            key: right_view[key] for key in sorted(right_view.keys() - left_view.keys())
        }
        removed = {
            key: left_view[key] for key in sorted(left_view.keys() - right_view.keys())
        }
        changed: dict[str, VariableChange] = {}
        for key in sorted(left_view.keys() & right_view.keys()):
            left_item = left_view[key]
            right_item = right_view[key]
            if left_item.value_hash == right_item.value_hash:
                continue
            changed[key] = VariableChange(
                key=key,
                left_hash=left_item.value_hash,
                right_hash=right_item.value_hash,
                left_secret=left_item.secret,
                right_secret=right_item.secret,
                left_source=left_item.source_environment,
                right_source=right_item.source_environment,
            )
        return VariableDiff(
            left_env=left,
            right_env=right,
            added=MappingProxyType(added),
            removed=MappingProxyType(removed),
            changed=MappingProxyType(changed),
        )

    def set_required(self, environment_id: str, keys: Iterable[str]) -> tuple[str, ...]:
        """Declare required variable keys for an environment."""

        normalized_env = validate_environment_id(environment_id)
        if isinstance(keys, (str, bytes, bytearray)):
            raise VariableValidationError(
                "required keys must be an iterable of variable keys",
                details={"field": "keys"},
            )
        try:
            normalized_keys = tuple(sorted({validate_variable_key(key) for key in keys}))
        except TypeError as exc:
            raise VariableValidationError(
                "required keys must be an iterable of variable keys",
                details={"field": "keys"},
            ) from exc
        with self._lock:
            self.environment(normalized_env)
            self._required[normalized_env] = normalized_keys
            return normalized_keys

    def required(self, environment_id: str) -> tuple[str, ...]:
        """Return the required keys declared for an environment."""

        normalized_env = validate_environment_id(environment_id)
        with self._lock:
            self.environment(normalized_env)
            return self._required.get(normalized_env, ())

    def validate_required(
        self,
        environment_id: str,
        keys: Iterable[str] | None = None,
    ) -> tuple[str, ...]:
        """Return resolved required keys or raise RequiredVariableError."""

        normalized_env = validate_environment_id(environment_id)
        required = (
            self.required(normalized_env)
            if keys is None
            else tuple(sorted({validate_variable_key(key) for key in keys}))
        )
        resolved = self.resolve_all(normalized_env)
        missing = tuple(key for key in required if key not in resolved)
        if missing:
            raise RequiredVariableError(normalized_env, missing)
        return required

    def export_records(self, environment_id: str) -> list[dict[str, Any]]:
        """Export direct variable metadata without leaking secret values."""

        return [
            variable.to_dict()
            for variable in self.direct_variables(environment_id).values()
        ]

    def replace_environment_variables(
        self,
        environment_id: str,
        variables: Iterable[EnvVariable],
    ) -> None:
        """Replace all direct variables for one environment."""

        normalized_env = validate_environment_id(environment_id)
        with self._lock:
            self.environment(normalized_env)
            replacement: dict[str, EnvVariable] = {}
            for variable in variables:
                if not isinstance(variable, EnvVariable):
                    raise VariableValidationError(
                        "variables must contain EnvVariable instances",
                        details={"value_type": type(variable).__name__},
                    )
                replacement[variable.key] = variable
            self._variables[normalized_env] = replacement

    def as_dict(self, environment_id: str) -> dict[str, Any]:
        """Return a JSON-compatible representation of direct variables."""

        return {
            "environment": validate_environment_id(environment_id),
            "required": list(self.required(environment_id)),
            "variables": {
                key: variable.to_dict()
                for key, variable in self.direct_variables(environment_id).items()
            },
        }


__all__ = [
    "ResolvedVariable",
    "VariableChange",
    "VariableDiff",
    "VariableStore",
]
