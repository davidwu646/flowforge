"""Drift detection between desired environment state and observed state."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from .errors import EnvironmentValidationError
from .models import (
    EnvironmentTier,
    canonical_json,
    coerce_tier,
    thaw_json,
    validate_environment_id,
)
from .variables import VariableStore


class DriftKind(StrEnum):
    """Direction of a desired-versus-observed mismatch."""

    MISSING = "missing"
    EXTRA = "extra"
    CHANGED = "changed"


class DriftSeverity(StrEnum):
    """Operational severity assigned to drift findings."""

    INFO = "info"
    WARNING = "warning"
    CRITICAL = "critical"


class DriftResource(StrEnum):
    """Kind of environment resource that drifted."""

    WORKFLOW = "workflow"
    VARIABLE = "variable"


def severity_for_tier(tier: EnvironmentTier | str) -> DriftSeverity:
    """Map an environment tier to a drift severity."""

    resolved = coerce_tier(tier)
    if resolved is EnvironmentTier.PROD:
        return DriftSeverity.CRITICAL
    if resolved is EnvironmentTier.DEV:
        return DriftSeverity.INFO
    return DriftSeverity.WARNING


@dataclass(frozen=True, slots=True)
class DriftItem:
    """One desired-versus-observed mismatch."""

    environment: str
    path: str
    resource_type: DriftResource
    kind: DriftKind
    severity: DriftSeverity
    expected: str | None
    observed: str | None
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "environment": self.environment,
            "path": self.path,
            "resource_type": self.resource_type.value,
            "kind": self.kind.value,
            "severity": self.severity.value,
            "expected": self.expected,
            "observed": self.observed,
            "message": self.message,
        }


@dataclass(frozen=True, slots=True)
class DriftReport:
    """Immutable drift findings plus summary counts."""

    items: tuple[DriftItem, ...]
    environments: tuple[str, ...]
    checked_at: datetime | None = None

    @property
    def has_drift(self) -> bool:
        return bool(self.items)

    @property
    def total(self) -> int:
        return len(self.items)

    @property
    def counts_by_kind(self) -> Mapping[str, int]:
        counts = {kind.value: 0 for kind in DriftKind}
        for item in self.items:
            counts[item.kind.value] += 1
        return MappingProxyType(counts)

    @property
    def counts_by_severity(self) -> Mapping[str, int]:
        counts = {severity.value: 0 for severity in DriftSeverity}
        for item in self.items:
            counts[item.severity.value] += 1
        return MappingProxyType(counts)

    @property
    def summary(self) -> dict[str, Any]:
        return {
            "total": self.total,
            "has_drift": self.has_drift,
            "by_kind": dict(self.counts_by_kind),
            "by_severity": dict(self.counts_by_severity),
        }

    def for_environment(self, environment_id: str) -> tuple[DriftItem, ...]:
        normalized = validate_environment_id(environment_id)
        return tuple(item for item in self.items if item.environment == normalized)

    def to_dict(self) -> dict[str, Any]:
        return {
            "environments": list(self.environments),
            "summary": self.summary,
            "items": [item.to_dict() for item in self.items],
        }


def _normalize_hash(value: object) -> str:
    if isinstance(value, Mapping):
        for key in ("value_hash", "snapshot_hash", "content_hash", "hash"):
            candidate = value.get(key)
            if isinstance(candidate, str) and candidate:
                return candidate
        return hashlib.sha256(canonical_json(thaw_json(value)).encode("utf-8")).hexdigest()
    if isinstance(value, str):
        return value
    return hashlib.sha256(canonical_json(thaw_json(value)).encode("utf-8")).hexdigest()


def _normalize_workflows(value: object, *, environment: str) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise EnvironmentValidationError(
            f"workflows for environment {environment!r} must be a mapping",
            details={"environment": environment, "field": "workflows"},
        )
    return {str(key): _normalize_hash(item) for key, item in value.items()}


def _normalize_variables(value: object, *, environment: str) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise EnvironmentValidationError(
            f"variables for environment {environment!r} must be a mapping",
            details={"environment": environment, "field": "variables"},
        )
    normalized: dict[str, str] = {}
    for key, item in value.items():
        if isinstance(item, Mapping) and "value_hash" in item:
            normalized[str(key)] = _normalize_hash(item)
        elif isinstance(item, str):
            normalized[str(key)] = hashlib.sha256(item.encode("utf-8")).hexdigest()
        else:
            normalized[str(key)] = _normalize_hash(item)
    return normalized


def _extract_environment_state(
    state: Mapping[str, Any],
    environment: str,
) -> dict[str, dict[str, str]]:
    if not isinstance(state, Mapping):
        raise EnvironmentValidationError(
            "desired and observed state must be mappings",
            details={"value_type": type(state).__name__},
        )
    environments = state.get("environments")
    if isinstance(environments, Mapping):
        raw = environments.get(environment)
        if raw is None:
            return {"workflows": {}, "variables": {}}
        if not isinstance(raw, Mapping):
            raise EnvironmentValidationError(
                f"state for environment {environment!r} must be a mapping",
                details={"environment": environment},
            )
        return {
            "workflows": _normalize_workflows(raw.get("workflows"), environment=environment),
            "variables": _normalize_variables(raw.get("variables"), environment=environment),
        }
    return {
        "workflows": _normalize_workflows(state.get("workflows"), environment=environment),
        "variables": _normalize_variables(state.get("variables"), environment=environment),
    }


def _ignored(path: str, ignore_rules: Sequence[str]) -> bool:
    resource, _, key = path.partition(".")
    for rule in ignore_rules:
        wildcard = rule.endswith("*") or rule.endswith("/")
        normalized = rule.rstrip("*/")
        if not normalized:
            continue
        if path == normalized or wildcard and path.startswith(normalized):
            return True
        if normalized == resource:
            return True
        if key and normalized.startswith(f"{resource}."):
            key_prefix = normalized[len(resource) + 1 :]
            if resource == "workflows":
                if key == key_prefix or key.startswith(f"{key_prefix}."):
                    return True
            elif key.startswith(key_prefix):
                return True
    return False


def _environment_tier(
    state: Mapping[str, Any],
    environment: str,
    explicit_tier: EnvironmentTier | str | None,
) -> EnvironmentTier:
    if explicit_tier is not None:
        return coerce_tier(explicit_tier)
    environments = state.get("environments")
    if isinstance(environments, Mapping):
        raw = environments.get(environment)
        if isinstance(raw, Mapping) and raw.get("tier") is not None:
            return coerce_tier(raw["tier"])
    if state.get("tier") is not None:
        return coerce_tier(state["tier"])
    return EnvironmentTier.CUSTOM


class DriftDetector:
    """Compare desired snapshots/variables with an observed mapping."""

    def __init__(
        self,
        variable_store: VariableStore | None = None,
        *,
        ignore_rules: Sequence[str] = (),
        clock: object | None = None,
    ) -> None:
        if isinstance(ignore_rules, (str, bytes, bytearray)):
            raise EnvironmentValidationError(
                "ignore_rules must be an iterable of path prefixes",
                details={"field": "ignore_rules"},
            )
        self._variable_store = variable_store
        self._ignore_rules = tuple(str(rule) for rule in ignore_rules)
        self._clock = clock

    @property
    def ignore_rules(self) -> tuple[str, ...]:
        return self._ignore_rules

    def desired_state(
        self,
        deployments: Mapping[str, Mapping[str, str]],
        *,
        environment_tiers: Mapping[str, EnvironmentTier | str] | None = None,
        variables: Mapping[str, Mapping[str, str]] | None = None,
    ) -> dict[str, Any]:
        """Build a desired-state document from deployed hashes and variables."""

        environments: dict[str, Any] = {}
        tiers = environment_tiers or {}
        variable_overrides = variables or {}
        for environment, workflows in deployments.items():
            normalized = validate_environment_id(environment)
            env_variables: dict[str, str] = {}
            if self._variable_store is not None:
                try:
                    resolved = self._variable_store.resolve_all(normalized)
                except Exception:
                    resolved = {}
                env_variables = {key: item.value_hash for key, item in resolved.items()}
            env_variables.update(
                {key: _normalize_hash(value) for key, value in variable_overrides.get(normalized, {}).items()}
            )
            environments[normalized] = {
                "tier": coerce_tier(tiers.get(normalized, EnvironmentTier.CUSTOM)).value,
                "workflows": dict(workflows),
                "variables": env_variables,
            }
        return {"environments": environments}

    def detect(
        self,
        desired: Mapping[str, Any],
        observed: Mapping[str, Any],
        *,
        environment: str | None = None,
        tier: EnvironmentTier | str | None = None,
        ignore_rules: Sequence[str] | None = None,
    ) -> DriftReport:
        """Detect missing, extra, and changed workflows and variables."""

        if not isinstance(desired, Mapping) or not isinstance(observed, Mapping):
            raise EnvironmentValidationError(
                "desired and observed state must be mappings",
                details={
                    "desired_type": type(desired).__name__,
                    "observed_type": type(observed).__name__,
                },
            )
        if isinstance(ignore_rules, (str, bytes, bytearray)):
            raise EnvironmentValidationError(
                "ignore_rules must be an iterable of path prefixes",
                details={"field": "ignore_rules"},
            )
        rules = self._ignore_rules if ignore_rules is None else tuple(str(rule) for rule in ignore_rules)
        desired_envs = desired.get("environments")
        observed_envs = observed.get("environments")
        if environment is not None:
            normalized_env = validate_environment_id(environment)
            environment_ids = (normalized_env,)
        elif isinstance(desired_envs, Mapping) or isinstance(observed_envs, Mapping):
            environment_ids = tuple(
                sorted(
                    set(desired_envs or {}) | set(observed_envs or {})
                )
            )
        else:
            environment_ids = ("custom",)
        items: list[DriftItem] = []
        for environment_id in environment_ids:
            normalized_env = validate_environment_id(environment_id)
            desired_env = _extract_environment_state(desired, normalized_env)
            observed_env = _extract_environment_state(observed, normalized_env)
            resolved_tier = _environment_tier(desired, normalized_env, tier)
            if tier is None and isinstance(desired_envs, Mapping):
                raw = desired_envs.get(normalized_env)
                if isinstance(raw, Mapping) and raw.get("tier") is not None:
                    resolved_tier = coerce_tier(raw["tier"])
            elif tier is None and isinstance(observed_envs, Mapping):
                raw = observed_envs.get(normalized_env)
                if isinstance(raw, Mapping) and raw.get("tier") is not None:
                    resolved_tier = coerce_tier(raw["tier"])
            severity = severity_for_tier(resolved_tier)
            for resource_type, desired_items, observed_items, root in (
                (
                    DriftResource.WORKFLOW,
                    desired_env["workflows"],
                    observed_env["workflows"],
                    "workflows",
                ),
                (
                    DriftResource.VARIABLE,
                    desired_env["variables"],
                    observed_env["variables"],
                    "variables",
                ),
            ):
                for key in sorted(set(desired_items) | set(observed_items)):
                    path = f"{root}.{key}"
                    if _ignored(path, rules):
                        continue
                    expected = desired_items.get(key)
                    actual = observed_items.get(key)
                    if expected == actual:
                        continue
                    if expected is not None and actual is None:
                        kind = DriftKind.MISSING
                        message = f"Desired {resource_type.value} {key!r} is missing"
                    elif expected is None and actual is not None:
                        kind = DriftKind.EXTRA
                        message = f"Observed {resource_type.value} {key!r} is not desired"
                    else:
                        kind = DriftKind.CHANGED
                        message = f"{resource_type.value.title()} {key!r} differs from desired state"
                    items.append(
                        DriftItem(
                            environment=normalized_env,
                            path=path,
                            resource_type=resource_type,
                            kind=kind,
                            severity=severity,
                            expected=expected,
                            observed=actual,
                            message=message,
                        )
                    )
        checked_at = None
        if self._clock is not None:
            from .models import utc_now

            checked_at = utc_now(self._clock)
        return DriftReport(
            items=tuple(items),
            environments=tuple(environment_ids),
            checked_at=checked_at,
        )

    def compare(
        self,
        desired: Mapping[str, Any],
        observed: Mapping[str, Any],
        **kwargs: Any,
    ) -> DriftReport:
        """Alias for :meth:`detect`."""

        return self.detect(desired, observed, **kwargs)


__all__ = [
    "DriftDetector",
    "DriftItem",
    "DriftKind",
    "DriftReport",
    "DriftResource",
    "DriftSeverity",
    "severity_for_tier",
]
