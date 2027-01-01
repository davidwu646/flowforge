"""Immutable models and canonical serialization for environment management."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from math import isfinite
from types import MappingProxyType
from typing import Any

from .errors import EnvironmentValidationError, SnapshotValidationError, VariableValidationError

ENVIRONMENT_ID_PATTERN = re.compile(r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$")
VARIABLE_KEY_PATTERN = re.compile(r"^[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)*$")
SHA256_HEX_PATTERN = re.compile(r"^[0-9a-f]{64}$")
SECRET_PLACEHOLDER = "***"
MAX_ENVIRONMENT_ID_LENGTH = 64
MAX_VARIABLE_KEY_LENGTH = 64
MAX_VARIABLE_VALUE_LENGTH = 8192
MAX_TEXT_LENGTH = 1024


class EnvironmentTier(StrEnum):
    """Deployment tier used for ordering and default protection."""

    DEV = "dev"
    STAGING = "staging"
    PROD = "prod"
    CUSTOM = "custom"


class ProtectionLevel(StrEnum):
    """Protection applied to releases targeting an environment."""

    NONE = "none"
    STANDARD = "standard"
    STRICT = "strict"


class PromotionStatus(StrEnum):
    """Lifecycle states of a promotion request."""

    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    APPLIED = "applied"
    ROLLED_BACK = "rolled_back"
    FAILED = "failed"


class DeployAction(StrEnum):
    """Kind of deployment record."""

    DEPLOY = "deploy"
    ROLLBACK = "rollback"


def ensure_utc(value: object, *, field_name: str) -> datetime:
    """Normalize a datetime to timezone-aware UTC."""

    if not isinstance(value, datetime):
        raise EnvironmentValidationError(
            f"{field_name} must be a datetime",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def parse_utc(value: object, *, field_name: str) -> datetime:
    """Parse an ISO-8601 string or normalize a datetime to UTC."""

    if isinstance(value, datetime):
        return ensure_utc(value, field_name=field_name)
    if not isinstance(value, str):
        raise EnvironmentValidationError(
            f"{field_name} must be an ISO-8601 timestamp",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise EnvironmentValidationError(
            f"{field_name} must be an ISO-8601 timestamp",
            details={"field": field_name, "value": value},
        ) from exc
    return ensure_utc(parsed, field_name=field_name)


def format_utc(value: datetime | None) -> str | None:
    """Format a timestamp consistently as UTC ISO-8601 with microseconds."""

    if value is None:
        return None
    return ensure_utc(value, field_name="timestamp").isoformat(timespec="microseconds")


def utc_now(clock: object | None = None) -> datetime:
    """Read the current UTC time from an injectable clock."""

    if clock is None:
        return datetime.now(timezone.utc)
    value = clock() if callable(clock) else getattr(clock, "now")()
    return ensure_utc(value, field_name="clock")


def _validate_text(
    value: object,
    *,
    field_name: str,
    error_type: type[Exception] = EnvironmentValidationError,
    max_length: int = MAX_TEXT_LENGTH,
    allow_empty: bool = False,
) -> str:
    if not isinstance(value, str):
        raise error_type(
            f"{field_name} must be a string",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    if not allow_empty and not value.strip():
        raise error_type(
            f"{field_name} must be a non-empty string",
            details={"field": field_name},
        )
    if len(value) > max_length:
        raise error_type(
            f"{field_name} must be at most {max_length} characters",
            details={"field": field_name, "length": len(value), "max_length": max_length},
        )
    if "\x00" in value or any(ord(char) < 32 and char not in "\n\t" for char in value):
        raise error_type(
            f"{field_name} contains unsupported control characters",
            details={"field": field_name},
        )
    return value


def validate_environment_id(value: object) -> str:
    """Validate a lowercase environment slug."""

    if not isinstance(value, str):
        raise EnvironmentValidationError(
            "environment id must be a string",
            details={"field": "environment", "value_type": type(value).__name__},
        )
    if (
        len(value) > MAX_ENVIRONMENT_ID_LENGTH
        or ENVIRONMENT_ID_PATTERN.fullmatch(value) is None
    ):
        raise EnvironmentValidationError(
            "environment id must be a lowercase slug such as 'prod' or 'us-east-1'",
            details={
                "field": "environment",
                "value": value,
                "pattern": ENVIRONMENT_ID_PATTERN.pattern,
            },
        )
    return value


def validate_variable_key(value: object) -> str:
    """Validate an UPPER_SNAKE_CASE variable key."""

    if not isinstance(value, str):
        raise VariableValidationError(
            "variable key must be a string",
            details={"field": "key", "value_type": type(value).__name__},
        )
    if len(value) > MAX_VARIABLE_KEY_LENGTH or VARIABLE_KEY_PATTERN.fullmatch(value) is None:
        raise VariableValidationError(
            "variable key must be UPPER_SNAKE_CASE",
            details={"field": "key", "value": value, "pattern": VARIABLE_KEY_PATTERN.pattern},
        )
    return value


def validate_sha256(value: object, *, field_name: str = "hash") -> str:
    """Validate a lowercase SHA-256 hexadecimal digest."""

    if not isinstance(value, str) or SHA256_HEX_PATTERN.fullmatch(value) is None:
        raise EnvironmentValidationError(
            f"{field_name} must be a 64-character lowercase SHA-256 hex digest",
            details={"field": field_name, "value": value},
        )
    return value


def coerce_tier(value: object) -> EnvironmentTier:
    """Coerce a string or enum member to an EnvironmentTier."""

    if isinstance(value, EnvironmentTier):
        return value
    if not isinstance(value, str):
        raise EnvironmentValidationError(
            "tier must be an EnvironmentTier or string",
            details={"field": "tier", "value_type": type(value).__name__},
        )
    try:
        return EnvironmentTier(value.strip().lower())
    except ValueError as exc:
        raise EnvironmentValidationError(
            "tier must be dev, staging, prod, or custom",
            details={"field": "tier", "allowed": [item.value for item in EnvironmentTier]},
        ) from exc


def coerce_protection_level(value: object) -> ProtectionLevel:
    """Coerce a string or enum member to a ProtectionLevel."""

    if isinstance(value, ProtectionLevel):
        return value
    if not isinstance(value, str):
        raise EnvironmentValidationError(
            "protection_level must be a ProtectionLevel or string",
            details={"field": "protection_level", "value_type": type(value).__name__},
        )
    try:
        return ProtectionLevel(value.strip().lower())
    except ValueError as exc:
        raise EnvironmentValidationError(
            "protection_level must be none, standard, or strict",
            details={
                "field": "protection_level",
                "allowed": [item.value for item in ProtectionLevel],
            },
        ) from exc


def coerce_promotion_status(value: object) -> PromotionStatus:
    """Coerce a string or enum member to a PromotionStatus."""

    if isinstance(value, PromotionStatus):
        return value
    if not isinstance(value, str):
        raise EnvironmentValidationError(
            "promotion status must be a PromotionStatus or string",
            details={"field": "status", "value_type": type(value).__name__},
        )
    try:
        return PromotionStatus(value.strip().lower())
    except ValueError as exc:
        raise EnvironmentValidationError(
            "promotion status is not supported",
            details={"field": "status", "allowed": [item.value for item in PromotionStatus]},
        ) from exc


def coerce_deploy_action(value: object) -> DeployAction:
    """Coerce a string or enum member to a DeployAction."""

    if isinstance(value, DeployAction):
        return value
    if not isinstance(value, str):
        raise EnvironmentValidationError(
            "deployment action must be a DeployAction or string",
            details={"field": "action", "value_type": type(value).__name__},
        )
    try:
        return DeployAction(value.strip().lower())
    except ValueError as exc:
        raise EnvironmentValidationError(
            "deployment action must be deploy or rollback",
            details={"field": "action", "allowed": [item.value for item in DeployAction]},
        ) from exc


def default_protection_level(tier: EnvironmentTier | str) -> ProtectionLevel:
    """Return the default protection level for a tier."""

    resolved = coerce_tier(tier)
    if resolved is EnvironmentTier.PROD:
        return ProtectionLevel.STRICT
    if resolved is EnvironmentTier.DEV:
        return ProtectionLevel.NONE
    return ProtectionLevel.STANDARD


def freeze_json(value: Any, *, path: str = "content") -> Any:
    """Recursively validate and freeze JSON-compatible data."""

    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if not isfinite(value):
            raise SnapshotValidationError(
                f"Snapshot content at {path} must contain finite numbers",
                details={"path": path, "value": repr(value)},
            )
        return value
    if isinstance(value, Mapping):
        frozen: dict[str, Any] = {}
        for key, nested in value.items():
            if not isinstance(key, str):
                raise SnapshotValidationError(
                    f"Snapshot content keys must be strings at {path}",
                    details={"path": path, "key_type": type(key).__name__},
                )
            frozen[key] = freeze_json(nested, path=f"{path}.{key}")
        return MappingProxyType(frozen)
    if isinstance(value, (list, tuple)):
        return tuple(freeze_json(item, path=f"{path}[{index}]") for index, item in enumerate(value))
    raise SnapshotValidationError(
        f"Snapshot content at {path} is not JSON-compatible",
        details={"path": path, "value_type": type(value).__name__},
    )


def thaw_json(value: Any) -> Any:
    """Return a mutable deep copy of frozen JSON-compatible data."""

    if isinstance(value, Mapping):
        return {str(key): thaw_json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [thaw_json(item) for item in value]
    return value


def canonical_json(value: Any) -> str:
    """Serialize JSON-compatible data deterministically for hashing."""

    return json.dumps(
        thaw_json(value),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def content_sha256(content: Mapping[str, Any]) -> str:
    """Compute the canonical SHA-256 digest of workflow content."""

    if not isinstance(content, Mapping):
        raise SnapshotValidationError(
            "snapshot content must be a mapping",
            details={"value_type": type(content).__name__},
        )
    return hashlib.sha256(canonical_json(content).encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class Environment:
    """An isolated deployment target such as dev, staging, or prod."""

    id: str
    name: str
    tier: EnvironmentTier
    protection_level: ProtectionLevel
    created_at: datetime
    description: str = ""
    parent_id: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "id", validate_environment_id(self.id))
        object.__setattr__(self, "name", _validate_text(self.name, field_name="name", max_length=128))
        object.__setattr__(self, "tier", coerce_tier(self.tier))
        object.__setattr__(
            self,
            "protection_level",
            coerce_protection_level(self.protection_level),
        )
        object.__setattr__(self, "created_at", ensure_utc(self.created_at, field_name="created_at"))
        object.__setattr__(
            self,
            "description",
            _validate_text(
                self.description,
                field_name="description",
                allow_empty=True,
            ),
        )
        if self.parent_id is not None:
            object.__setattr__(self, "parent_id", validate_environment_id(self.parent_id))
            if self.parent_id == self.id:
                raise EnvironmentValidationError(
                    "environment cannot be its own parent",
                    details={"environment": self.id, "parent_id": self.parent_id},
                )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "tier": self.tier.value,
            "protection_level": self.protection_level.value,
            "created_at": format_utc(self.created_at),
            "description": self.description,
            "parent_id": self.parent_id,
        }


@dataclass(frozen=True, slots=True)
class EnvVariable:
    """One environment variable with secret-safe repr and export behavior."""

    key: str
    value: str
    secret: bool
    updated_at: datetime
    updated_by: str
    needs_reentry: bool = False
    value_hash: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "key", validate_variable_key(self.key))
        if self.secret and self.needs_reentry and self.value not in ("", SECRET_PLACEHOLDER):
            raise VariableValidationError(
                "secret values requiring re-entry must be blank or masked",
                details={"field": "value", "key": self.key},
            )
        if self.secret and self.value == SECRET_PLACEHOLDER:
            object.__setattr__(self, "needs_reentry", True)
        if not isinstance(self.value, str):
            raise VariableValidationError(
                "variable value must be a string",
                details={"field": "value", "value_type": type(self.value).__name__},
            )
        if len(self.value) > MAX_VARIABLE_VALUE_LENGTH or "\x00" in self.value:
            raise VariableValidationError(
                "variable value is invalid or too long",
                details={"field": "value", "max_length": MAX_VARIABLE_VALUE_LENGTH},
            )
        if not isinstance(self.secret, bool) or not isinstance(self.needs_reentry, bool):
            raise VariableValidationError(
                "secret and needs_reentry flags must be booleans",
                details={"field": "secret"},
            )
        object.__setattr__(self, "updated_at", ensure_utc(self.updated_at, field_name="updated_at"))
        object.__setattr__(
            self,
            "updated_by",
            _validate_text(self.updated_by, field_name="updated_by", max_length=128),
        )
        computed = hashlib.sha256(self.value.encode("utf-8")).hexdigest()
        if self.needs_reentry:
            if self.value_hash:
                try:
                    validate_sha256(self.value_hash, field_name="value_hash")
                except EnvironmentValidationError as exc:
                    raise VariableValidationError(
                        "value_hash must be a SHA-256 hex digest",
                        details={"field": "value_hash", "value": self.value_hash},
                    ) from exc
            elif self.secret:
                raise VariableValidationError(
                    "secret variables requiring re-entry must include value_hash",
                    details={"field": "value_hash", "key": self.key},
                )
        elif self.value_hash:
            try:
                validate_sha256(self.value_hash, field_name="value_hash")
            except EnvironmentValidationError as exc:
                raise VariableValidationError(
                    "value_hash must be a SHA-256 hex digest",
                    details={"field": "value_hash", "value": self.value_hash},
                ) from exc
            if self.value_hash != computed:
                raise VariableValidationError(
                    "value_hash does not match the variable value",
                    details={"field": "value_hash"},
                )
        object.__setattr__(
            self,
            "value_hash",
            self.value_hash if self.value_hash else computed,
        )

    def __repr__(self) -> str:
        rendered = repr(SECRET_PLACEHOLDER) if self.secret else repr(self.value)
        return (
            f"EnvVariable(key={self.key!r}, value={rendered}, secret={self.secret!r}, "
            f"updated_at={self.updated_at!r}, updated_by={self.updated_by!r}, "
            f"needs_reentry={self.needs_reentry!r})"
        )

    __str__ = __repr__

    def to_dict(self) -> dict[str, Any]:
        """Export metadata with secret values replaced by a placeholder and hash."""

        return {
            "key": self.key,
            "value": SECRET_PLACEHOLDER if self.secret else self.value,
            "secret": self.secret,
            "value_hash": self.value_hash,
            "needs_reentry": self.needs_reentry,
            "updated_at": format_utc(self.updated_at),
            "updated_by": self.updated_by,
        }


@dataclass(frozen=True, slots=True)
class WorkflowSnapshot:
    """Immutable workflow content addressed by its canonical SHA-256 hash."""

    workflow_id: str
    version: str
    content: Mapping[str, Any]
    created_at: datetime
    created_by: str
    source_environment: str | None = None
    content_hash: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "workflow_id",
            _validate_text(self.workflow_id, field_name="workflow_id", max_length=128),
        )
        object.__setattr__(
            self,
            "version",
            _validate_text(self.version, field_name="version", max_length=128),
        )
        if not isinstance(self.content, Mapping):
            raise SnapshotValidationError(
                "snapshot content must be a mapping",
                details={"value_type": type(self.content).__name__},
            )
        frozen = freeze_json(self.content)
        object.__setattr__(self, "content", frozen)
        object.__setattr__(self, "created_at", ensure_utc(self.created_at, field_name="created_at"))
        object.__setattr__(
            self,
            "created_by",
            _validate_text(self.created_by, field_name="created_by", max_length=128),
        )
        if self.source_environment is not None:
            object.__setattr__(
                self,
                "source_environment",
                validate_environment_id(self.source_environment),
            )
        expected = content_sha256(frozen)
        if self.content_hash:
            try:
                validate_sha256(self.content_hash, field_name="content_hash")
            except EnvironmentValidationError as exc:
                raise SnapshotValidationError(
                    "content_hash must be a SHA-256 hex digest",
                    details={"field": "content_hash"},
                ) from exc
            if self.content_hash != expected:
                raise SnapshotValidationError(
                    "content_hash does not match canonical snapshot content",
                    details={
                        "field": "content_hash",
                        "expected": expected,
                        "actual": self.content_hash,
                    },
                )
        else:
            object.__setattr__(self, "content_hash", expected)

    def to_dict(self) -> dict[str, Any]:
        return {
            "workflow_id": self.workflow_id,
            "version": self.version,
            "content": thaw_json(self.content),
            "content_hash": self.content_hash,
            "created_at": format_utc(self.created_at),
            "created_by": self.created_by,
            "source_environment": self.source_environment,
        }


@dataclass(frozen=True, slots=True)
class Promotion:
    """A release promotion request and its approval/application state."""

    id: str
    workflow_id: str
    from_env: str
    to_env: str
    snapshot_hash: str
    requested_by: str
    created_at: datetime
    status: PromotionStatus = PromotionStatus.PENDING
    approved_by: str | None = None
    approved_at: datetime | None = None
    applied_at: datetime | None = None
    rejected_at: datetime | None = None
    rolled_back_at: datetime | None = None
    updated_at: datetime | None = None
    notes: str = ""
    force: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "id",
            _validate_text(self.id, field_name="promotion_id", max_length=128),
        )
        object.__setattr__(
            self,
            "workflow_id",
            _validate_text(self.workflow_id, field_name="workflow_id", max_length=128),
        )
        object.__setattr__(self, "from_env", validate_environment_id(self.from_env))
        object.__setattr__(self, "to_env", validate_environment_id(self.to_env))
        if self.from_env == self.to_env:
            raise EnvironmentValidationError(
                "promotion source and target environments must differ",
                details={"from_env": self.from_env, "to_env": self.to_env},
            )
        object.__setattr__(
            self,
            "snapshot_hash",
            validate_sha256(self.snapshot_hash, field_name="snapshot_hash"),
        )
        object.__setattr__(
            self,
            "requested_by",
            _validate_text(self.requested_by, field_name="requested_by", max_length=128),
        )
        object.__setattr__(self, "status", coerce_promotion_status(self.status))
        object.__setattr__(self, "created_at", ensure_utc(self.created_at, field_name="created_at"))
        for field_name in (
            "approved_at",
            "applied_at",
            "rejected_at",
            "rolled_back_at",
            "updated_at",
        ):
            value = getattr(self, field_name)
            if value is not None:
                object.__setattr__(self, field_name, ensure_utc(value, field_name=field_name))
        if self.updated_at is None:
            object.__setattr__(self, "updated_at", self.created_at)
        if self.approved_by is not None:
            object.__setattr__(
                self,
                "approved_by",
                _validate_text(self.approved_by, field_name="approved_by", max_length=128),
            )
        object.__setattr__(
            self,
            "notes",
            _validate_text(self.notes, field_name="notes", allow_empty=True, max_length=4096),
        )
        if not isinstance(self.force, bool):
            raise EnvironmentValidationError(
                "force must be a boolean",
                details={"field": "force"},
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "workflow_id": self.workflow_id,
            "from_env": self.from_env,
            "to_env": self.to_env,
            "snapshot_hash": self.snapshot_hash,
            "status": self.status.value,
            "requested_by": self.requested_by,
            "approved_by": self.approved_by,
            "created_at": format_utc(self.created_at),
            "updated_at": format_utc(self.updated_at),
            "approved_at": format_utc(self.approved_at),
            "applied_at": format_utc(self.applied_at),
            "rejected_at": format_utc(self.rejected_at),
            "rolled_back_at": format_utc(self.rolled_back_at),
            "notes": self.notes,
            "force": self.force,
        }


@dataclass(frozen=True, slots=True)
class DeploymentRecord:
    """One immutable deployment or rollback event in an environment."""

    environment: str
    workflow_id: str
    snapshot_hash: str
    deployed_at: datetime
    deployed_by: str
    previous_hash: str | None = None
    action: DeployAction = DeployAction.DEPLOY
    promotion_id: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "environment", validate_environment_id(self.environment))
        object.__setattr__(
            self,
            "workflow_id",
            _validate_text(self.workflow_id, field_name="workflow_id", max_length=128),
        )
        object.__setattr__(
            self,
            "snapshot_hash",
            validate_sha256(self.snapshot_hash, field_name="snapshot_hash"),
        )
        object.__setattr__(self, "deployed_at", ensure_utc(self.deployed_at, field_name="deployed_at"))
        object.__setattr__(
            self,
            "deployed_by",
            _validate_text(self.deployed_by, field_name="deployed_by", max_length=128),
        )
        if self.previous_hash is not None:
            object.__setattr__(
                self,
                "previous_hash",
                validate_sha256(self.previous_hash, field_name="previous_hash"),
            )
        object.__setattr__(self, "action", coerce_deploy_action(self.action))
        if self.promotion_id is not None:
            object.__setattr__(
                self,
                "promotion_id",
                _validate_text(self.promotion_id, field_name="promotion_id", max_length=128),
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "environment": self.environment,
            "workflow_id": self.workflow_id,
            "snapshot_hash": self.snapshot_hash,
            "deployed_at": format_utc(self.deployed_at),
            "deployed_by": self.deployed_by,
            "previous_hash": self.previous_hash,
            "action": self.action.value,
            "promotion_id": self.promotion_id,
        }


__all__ = [
    "DeployAction",
    "DeploymentRecord",
    "ENVIRONMENT_ID_PATTERN",
    "EnvVariable",
    "Environment",
    "EnvironmentTier",
    "MAX_ENVIRONMENT_ID_LENGTH",
    "MAX_TEXT_LENGTH",
    "MAX_VARIABLE_KEY_LENGTH",
    "MAX_VARIABLE_VALUE_LENGTH",
    "Promotion",
    "PromotionStatus",
    "ProtectionLevel",
    "SECRET_PLACEHOLDER",
    "SHA256_HEX_PATTERN",
    "VARIABLE_KEY_PATTERN",
    "WorkflowSnapshot",
    "canonical_json",
    "coerce_deploy_action",
    "coerce_protection_level",
    "coerce_promotion_status",
    "coerce_tier",
    "content_sha256",
    "default_protection_level",
    "ensure_utc",
    "format_utc",
    "freeze_json",
    "parse_utc",
    "thaw_json",
    "utc_now",
    "validate_environment_id",
    "validate_sha256",
    "validate_variable_key",
]
