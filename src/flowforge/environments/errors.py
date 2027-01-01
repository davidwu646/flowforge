"""Structured errors for FlowForge environment and release management."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from ..domain.errors import FlowForgeError, ValidationError


class EnvironmentError(FlowForgeError):
    """Base class for environment, variable, snapshot, and promotion failures."""

    code = "ENVIRONMENT_ERROR"


class EnvironmentValidationError(ValidationError, EnvironmentError):
    """Raised when environment input or state is malformed."""

    code = "ENVIRONMENT_VALIDATION_ERROR"


class UnknownEnvironmentError(EnvironmentError):
    """Raised when an environment identifier cannot be found."""

    code = "UNKNOWN_ENVIRONMENT"

    def __init__(self, environment_id: object) -> None:
        self.environment_id = environment_id
        super().__init__(
            f"Unknown environment {environment_id!r}",
            details={"environment": environment_id},
        )


class EnvironmentAlreadyExistsError(EnvironmentError):
    """Raised when creating an environment with a duplicate identifier."""

    code = "ENVIRONMENT_ALREADY_EXISTS"

    def __init__(self, environment_id: str) -> None:
        self.environment_id = environment_id
        super().__init__(
            f"Environment {environment_id!r} already exists",
            details={"environment": environment_id},
        )


class EnvironmentInUseError(EnvironmentError):
    """Raised when deleting an environment that is still referenced."""

    code = "ENVIRONMENT_IN_USE"

    def __init__(
        self,
        environment_id: str,
        *,
        reason: str,
        references: Sequence[str] = (),
    ) -> None:
        self.environment_id = environment_id
        self.reason = reason
        self.references = tuple(references)
        super().__init__(
            f"Environment {environment_id!r} cannot be deleted: {reason}",
            details={
                "environment": environment_id,
                "reason": reason,
                "references": list(self.references),
            },
        )


class PromotionError(EnvironmentError):
    """Base class for promotion lifecycle failures."""

    code = "PROMOTION_ERROR"


class InvalidPromotionError(PromotionError):
    """Raised when a promotion request or transition is invalid."""

    code = "INVALID_PROMOTION"

    def __init__(
        self,
        message: str,
        *,
        promotion_id: str | None = None,
        rule: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.promotion_id = promotion_id
        self.rule = rule
        payload: dict[str, Any] = dict(details or {})
        if promotion_id is not None:
            payload["promotion_id"] = promotion_id
        if rule is not None:
            payload["rule"] = rule
        super().__init__(message, details=payload)


class ProtectionRuleError(PromotionError):
    """Raised when a promotion violates a protection policy."""

    code = "PROTECTION_RULE_VIOLATION"

    def __init__(
        self,
        message: str,
        *,
        rule: str,
        promotion_id: str | None = None,
        environment: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.rule = rule
        self.promotion_id = promotion_id
        self.environment = environment
        payload: dict[str, Any] = {"rule": rule}
        if promotion_id is not None:
            payload["promotion_id"] = promotion_id
        if environment is not None:
            payload["environment"] = environment
        if details is not None:
            payload.update(details)
        super().__init__(message, details=payload)


class PromotionNotFoundError(PromotionError):
    """Raised when a promotion identifier cannot be found."""

    code = "PROMOTION_NOT_FOUND"

    def __init__(self, promotion_id: str) -> None:
        self.promotion_id = promotion_id
        super().__init__(
            f"Promotion {promotion_id!r} was not found",
            details={"promotion_id": promotion_id},
        )


class VariableError(EnvironmentError):
    """Base class for environment variable failures."""

    code = "VARIABLE_ERROR"


class VariableValidationError(ValidationError, VariableError):
    """Raised when a variable key, value, or metadata is invalid."""

    code = "VARIABLE_VALIDATION_ERROR"


class VariableNotFoundError(VariableError):
    """Raised when a required variable is not present."""

    code = "VARIABLE_NOT_FOUND"

    def __init__(self, key: str, environment: str) -> None:
        self.key = key
        self.environment = environment
        super().__init__(
            f"Variable {key!r} is not defined for environment {environment!r}",
            details={"key": key, "environment": environment},
        )


class VariableCycleError(VariableError):
    """Raised when environment parent links contain a cycle."""

    code = "VARIABLE_INHERITANCE_CYCLE"

    def __init__(self, cycle: Sequence[str]) -> None:
        path = tuple(cycle)
        if path and path[0] != path[-1]:
            path = (*path, path[0])
        self.cycle = path
        super().__init__(
            "Environment inheritance cycle detected: " + " -> ".join(path),
            details={"cycle": list(path)},
        )


class RequiredVariableError(VariableError):
    """Raised when one or more required variables are missing."""

    code = "REQUIRED_VARIABLE_MISSING"

    def __init__(self, environment: str, missing: Sequence[str]) -> None:
        self.environment = environment
        self.missing = tuple(missing)
        super().__init__(
            f"Environment {environment!r} is missing required variables: "
            + ", ".join(self.missing),
            details={"environment": environment, "missing": list(self.missing)},
        )


class SnapshotError(EnvironmentError):
    """Base class for workflow snapshot failures."""

    code = "SNAPSHOT_ERROR"


class SnapshotValidationError(ValidationError, SnapshotError):
    """Raised when snapshot content or metadata is invalid."""

    code = "SNAPSHOT_VALIDATION_ERROR"


class SnapshotNotFoundError(SnapshotError):
    """Raised when a snapshot hash cannot be found."""

    code = "SNAPSHOT_NOT_FOUND"

    def __init__(self, snapshot_hash: str) -> None:
        self.snapshot_hash = snapshot_hash
        super().__init__(
            f"Snapshot {snapshot_hash!r} was not found",
            details={"snapshot_hash": snapshot_hash},
        )


class DeploymentNotFoundError(EnvironmentError):
    """Raised when a requested deployment record cannot be found."""

    code = "DEPLOYMENT_NOT_FOUND"

    def __init__(self, environment: str, workflow_id: str | None = None) -> None:
        self.environment = environment
        self.workflow_id = workflow_id
        suffix = f" for workflow {workflow_id!r}" if workflow_id is not None else ""
        super().__init__(
            f"No deployment found in environment {environment!r}{suffix}",
            details={"environment": environment, "workflow_id": workflow_id},
        )


class StateImportError(EnvironmentError):
    """Raised when exported environment state cannot be imported."""

    code = "STATE_IMPORT_ERROR"


__all__ = [
    "DeploymentNotFoundError",
    "EnvironmentAlreadyExistsError",
    "EnvironmentError",
    "EnvironmentInUseError",
    "EnvironmentValidationError",
    "InvalidPromotionError",
    "PromotionError",
    "PromotionNotFoundError",
    "ProtectionRuleError",
    "RequiredVariableError",
    "SnapshotError",
    "SnapshotNotFoundError",
    "SnapshotValidationError",
    "StateImportError",
    "UnknownEnvironmentError",
    "VariableCycleError",
    "VariableError",
    "VariableNotFoundError",
    "VariableValidationError",
]
