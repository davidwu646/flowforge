"""State serialization helpers for environment export and import."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .errors import StateImportError
from .models import (
    SECRET_PLACEHOLDER,
    DeploymentRecord,
    EnvVariable,
    Environment,
    Promotion,
    WorkflowSnapshot,
    parse_utc,
)

STATE_FORMAT = "flowforge.environments.state"
STATE_VERSION = 1


@dataclass(frozen=True, slots=True)
class ImportResult:
    """Counts and secret re-entry status from a state import."""

    environments: int
    variables: int
    snapshots: int
    deployments: int
    promotions: int
    secrets_needing_reentry: tuple[str, ...] = ()
    replaced: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "environments": self.environments,
            "variables": self.variables,
            "snapshots": self.snapshots,
            "deployments": self.deployments,
            "promotions": self.promotions,
            "secrets_needing_reentry": list(self.secrets_needing_reentry),
            "replaced": self.replaced,
        }


def require_mapping(value: object, *, field: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise StateImportError(
            f"State field {field!r} must be a mapping",
            details={"field": field, "value_type": type(value).__name__},
        )
    return value


def require_sequence(value: object, *, field: str) -> Sequence[Any]:
    if isinstance(value, (str, bytes, bytearray)) or not isinstance(value, Sequence):
        raise StateImportError(
            f"State field {field!r} must be a list",
            details={"field": field, "value_type": type(value).__name__},
        )
    return value


def _require_key(mapping: Mapping[str, Any], key: str, *, context: str) -> Any:
    if key not in mapping:
        raise StateImportError(
            f"Missing required field {key!r} in {context}",
            details={"field": key, "context": context},
        )
    return mapping[key]


def _environment_from_mapping(value: object) -> Environment:
    mapping = require_mapping(value, field="environments[]")
    try:
        return Environment(
            id=_require_key(mapping, "id", context="environment"),
            name=_require_key(mapping, "name", context="environment"),
            tier=_require_key(mapping, "tier", context="environment"),
            protection_level=_require_key(mapping, "protection_level", context="environment"),
            created_at=parse_utc(
                _require_key(mapping, "created_at", context="environment"),
                field_name="created_at",
            ),
            description=mapping.get("description", ""),
            parent_id=mapping.get("parent_id"),
        )
    except StateImportError:
        raise
    except Exception as exc:
        raise StateImportError(
            "Invalid environment definition in state",
            details={"error": str(exc)},
        ) from exc


def _variable_from_mapping(
    key: object,
    value: object,
    *,
    environment: str,
) -> tuple[EnvVariable, bool]:
    mapping = require_mapping(value, field=f"variables.{environment}.{key}")
    try:
        variable_key = mapping.get("key", key)
        secret = mapping.get("secret", False)
        if not isinstance(secret, bool):
            raise StateImportError("variable secret flag must be a boolean")
        raw_value = mapping.get("value", "")
        needs_reentry = bool(mapping.get("needs_reentry", False))
        if secret:
            if raw_value not in (SECRET_PLACEHOLDER, ""):
                raise StateImportError(
                    "Secret variable values must be exported as placeholders",
                    details={"environment": environment, "key": str(variable_key)},
                )
            value_hash = mapping.get("value_hash", "")
            if not value_hash:
                raise StateImportError(
                    "Secret variables must include a value_hash",
                    details={"environment": environment, "key": str(variable_key)},
                )
            variable = EnvVariable(
                key=variable_key,
                value="",
                secret=True,
                updated_at=parse_utc(
                    mapping.get("updated_at"),
                    field_name="updated_at",
                ),
                updated_by=mapping.get("updated_by", "import"),
                needs_reentry=True,
                value_hash=value_hash,
            )
            return variable, True
        variable = EnvVariable(
            key=variable_key,
            value=raw_value,
            secret=False,
            updated_at=parse_utc(
                mapping.get("updated_at"),
                field_name="updated_at",
            ),
            updated_by=mapping.get("updated_by", "import"),
            needs_reentry=needs_reentry,
            value_hash=mapping.get("value_hash", ""),
        )
        return variable, False
    except StateImportError:
        raise
    except Exception as exc:
        raise StateImportError(
            "Invalid variable definition in state",
            details={"environment": environment, "key": str(key), "error": str(exc)},
        ) from exc


def _snapshot_from_mapping(value: object) -> WorkflowSnapshot:
    mapping = require_mapping(value, field="snapshots[]")
    try:
        return WorkflowSnapshot(
            workflow_id=_require_key(mapping, "workflow_id", context="snapshot"),
            version=_require_key(mapping, "version", context="snapshot"),
            content=_require_key(mapping, "content", context="snapshot"),
            content_hash=mapping.get("content_hash", ""),
            created_at=parse_utc(
                _require_key(mapping, "created_at", context="snapshot"),
                field_name="created_at",
            ),
            created_by=_require_key(mapping, "created_by", context="snapshot"),
            source_environment=mapping.get("source_environment"),
        )
    except StateImportError:
        raise
    except Exception as exc:
        raise StateImportError(
            "Invalid snapshot definition in state",
            details={"error": str(exc)},
        ) from exc


def _deployment_from_mapping(value: object) -> DeploymentRecord:
    mapping = require_mapping(value, field="deployments[]")
    try:
        return DeploymentRecord(
            environment=_require_key(mapping, "environment", context="deployment"),
            workflow_id=_require_key(mapping, "workflow_id", context="deployment"),
            snapshot_hash=_require_key(mapping, "snapshot_hash", context="deployment"),
            deployed_at=parse_utc(
                _require_key(mapping, "deployed_at", context="deployment"),
                field_name="deployed_at",
            ),
            deployed_by=_require_key(mapping, "deployed_by", context="deployment"),
            previous_hash=mapping.get("previous_hash"),
            action=mapping.get("action", "deploy"),
            promotion_id=mapping.get("promotion_id"),
        )
    except StateImportError:
        raise
    except Exception as exc:
        raise StateImportError(
            "Invalid deployment definition in state",
            details={"error": str(exc)},
        ) from exc


def _promotion_from_mapping(value: object) -> Promotion:
    mapping = require_mapping(value, field="promotions[]")
    try:
        return Promotion(
            id=_require_key(mapping, "id", context="promotion"),
            workflow_id=_require_key(mapping, "workflow_id", context="promotion"),
            from_env=_require_key(mapping, "from_env", context="promotion"),
            to_env=_require_key(mapping, "to_env", context="promotion"),
            snapshot_hash=_require_key(mapping, "snapshot_hash", context="promotion"),
            requested_by=_require_key(mapping, "requested_by", context="promotion"),
            created_at=parse_utc(
                _require_key(mapping, "created_at", context="promotion"),
                field_name="created_at",
            ),
            status=mapping.get("status", "pending"),
            approved_by=mapping.get("approved_by"),
            approved_at=(
                None
                if mapping.get("approved_at") is None
                else parse_utc(mapping["approved_at"], field_name="approved_at")
            ),
            applied_at=(
                None
                if mapping.get("applied_at") is None
                else parse_utc(mapping["applied_at"], field_name="applied_at")
            ),
            rejected_at=(
                None
                if mapping.get("rejected_at") is None
                else parse_utc(mapping["rejected_at"], field_name="rejected_at")
            ),
            rolled_back_at=(
                None
                if mapping.get("rolled_back_at") is None
                else parse_utc(mapping["rolled_back_at"], field_name="rolled_back_at")
            ),
            updated_at=(
                None
                if mapping.get("updated_at") is None
                else parse_utc(mapping["updated_at"], field_name="updated_at")
            ),
            notes=mapping.get("notes", ""),
            force=bool(mapping.get("force", False)),
        )
    except StateImportError:
        raise
    except Exception as exc:
        raise StateImportError(
            "Invalid promotion definition in state",
            details={"error": str(exc)},
        ) from exc


def parse_exported_state(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and parse a state document into typed records."""

    if payload.get("format") != STATE_FORMAT:
        raise StateImportError(
            "Unsupported environment state format",
            details={"format": payload.get("format"), "expected": STATE_FORMAT},
        )
    if payload.get("version") != STATE_VERSION:
        raise StateImportError(
            "Unsupported environment state version",
            details={"version": payload.get("version"), "expected": STATE_VERSION},
        )
    environments = [
        _environment_from_mapping(item)
        for item in require_sequence(payload.get("environments", []), field="environments")
    ]
    variables: dict[str, tuple[tuple[str, ...], dict[str, EnvVariable]]] = {}
    raw_variables = require_mapping(payload.get("variables", {}), field="variables")
    secret_paths: list[str] = []
    for env_id, env_payload in raw_variables.items():
        mapping = require_mapping(env_payload, field=f"variables.{env_id}")
        required_raw = mapping.get("required", [])
        required = tuple(str(item) for item in require_sequence(required_raw, field="required"))
        raw_entries = require_mapping(mapping.get("variables", {}), field="variables.entries")
        parsed: dict[str, EnvVariable] = {}
        for key, item in raw_entries.items():
            variable, is_secret = _variable_from_mapping(key, item, environment=str(env_id))
            parsed[variable.key] = variable
            if is_secret:
                secret_paths.append(f"{env_id}.{variable.key}")
        variables[str(env_id)] = (required, parsed)
    snapshots = [
        _snapshot_from_mapping(item)
        for item in require_sequence(payload.get("snapshots", []), field="snapshots")
    ]
    deployments = [
        _deployment_from_mapping(item)
        for item in require_sequence(payload.get("deployments", []), field="deployments")
    ]
    current_deployments = [
        _deployment_from_mapping(item)
        for item in require_sequence(
            payload.get("current_deployments", []),
            field="current_deployments",
        )
    ]
    promotions = [
        _promotion_from_mapping(item)
        for item in require_sequence(payload.get("promotions", []), field="promotions")
    ]
    return {
        "environments": environments,
        "variables": variables,
        "snapshots": snapshots,
        "deployments": deployments,
        "current_deployments": current_deployments,
        "promotions": promotions,
        "secret_paths": tuple(sorted(secret_paths)),
    }


__all__ = [
    "ImportResult",
    "STATE_FORMAT",
    "STATE_VERSION",
    "parse_exported_state",
    "require_mapping",
    "require_sequence",
]
