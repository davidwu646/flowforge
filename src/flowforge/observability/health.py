"""Thread-safe health-check registry with aggregate status reporting."""

from __future__ import annotations

import copy
import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from threading import RLock
from time import perf_counter
from typing import Any, TypeAlias, cast

from .errors import (
    DuplicateHealthCheckError,
    HealthCheckValidationError,
)


class HealthStatus(StrEnum):
    """Possible statuses of one health check or an aggregate report."""

    HEALTHY = "healthy"
    DEGRADED = "degraded"
    UNHEALTHY = "unhealthy"


def _coerce_status(value: object, *, field_name: str) -> HealthStatus:
    if isinstance(value, HealthStatus):
        return value
    if isinstance(value, str):
        try:
            return HealthStatus(value.strip().lower())
        except ValueError:
            pass
    raise HealthCheckValidationError(
        f"{field_name} must be one of: healthy, degraded, unhealthy",
        details={"field": field_name, "value": repr(value)},
    )


def _validate_duration(value: object, *, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise HealthCheckValidationError(
            f"{field_name} must be a non-negative finite number",
            details={"field": field_name, "value": repr(value)},
        )
    normalized = float(value)
    if not math.isfinite(normalized) or normalized < 0.0:
        raise HealthCheckValidationError(
            f"{field_name} must be a non-negative finite number",
            details={"field": field_name, "value": normalized},
        )
    return normalized


def _copy_detail(value: Any) -> Any:
    try:
        return copy.deepcopy(value)
    except Exception:
        return repr(value)


@dataclass(frozen=True, slots=True)
class HealthCheckOutcome:
    """Rich result returned by a health-check callable."""

    status: HealthStatus | str
    detail: Any = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "status",
            _coerce_status(self.status, field_name="HealthCheckOutcome.status"),
        )


@dataclass(frozen=True, slots=True)
class HealthCheckResult:
    """Measured result for one registered check."""

    name: str
    status: HealthStatus | str
    detail: Any = None
    duration_ms: float = 0.0
    error: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise HealthCheckValidationError(
                "HealthCheckResult.name must be a non-empty string",
                details={"field": "name", "value": repr(self.name)},
            )
        object.__setattr__(
            self,
            "status",
            _coerce_status(self.status, field_name="HealthCheckResult.status"),
        )
        object.__setattr__(
            self,
            "duration_ms",
            _validate_duration(self.duration_ms, field_name="duration_ms"),
        )
        if self.error is not None and not isinstance(self.error, str):
            raise HealthCheckValidationError(
                "HealthCheckResult.error must be a string or None",
                details={"field": "error", "value_type": type(self.error).__name__},
            )

    @property
    def duration_seconds(self) -> float:
        """Elapsed check duration in seconds."""

        return self.duration_ms / 1000.0

    @property
    def healthy(self) -> bool:
        """Return whether this check is fully healthy."""

        return self.status is HealthStatus.HEALTHY

    def to_dict(self) -> dict[str, Any]:
        """Return an isolated JSON-compatible representation."""

        status = cast(HealthStatus, self.status)
        return {
            "name": self.name,
            "status": status.value,
            "detail": _copy_detail(self.detail),
            "duration_ms": self.duration_ms,
            "duration_seconds": self.duration_seconds,
            "error": self.error,
        }


@dataclass(frozen=True, slots=True)
class HealthReport:
    """Aggregate output of :meth:`HealthCheckRegistry.run`."""

    overall: HealthStatus | str
    checks: tuple[HealthCheckResult, ...]
    duration_ms: float = 0.0

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "overall",
            _coerce_status(self.overall, field_name="HealthReport.overall"),
        )
        object.__setattr__(self, "checks", tuple(self.checks))
        object.__setattr__(
            self,
            "duration_ms",
            _validate_duration(self.duration_ms, field_name="duration_ms"),
        )

    @property
    def status(self) -> HealthStatus:
        """Alias for :attr:`overall`."""

        return cast(HealthStatus, self.overall)

    @property
    def duration_seconds(self) -> float:
        """Total elapsed run duration in seconds."""

        return self.duration_ms / 1000.0

    @property
    def healthy(self) -> bool:
        """Return whether the aggregate report is fully healthy."""

        return self.status is HealthStatus.HEALTHY

    def to_dict(self) -> dict[str, Any]:
        """Return an isolated JSON-compatible representation."""

        status = self.status
        return {
            "overall": status.value,
            "status": status.value,
            "duration_ms": self.duration_ms,
            "duration_seconds": self.duration_seconds,
            "checks": [check.to_dict() for check in self.checks],
        }


HealthCheckCallable: TypeAlias = Callable[
    [],
    bool
    | Mapping[str, Any]
    | tuple[bool | HealthStatus, Any]
    | HealthCheckOutcome
    | HealthCheckResult,
]


def _normalize_check_output(value: object) -> tuple[HealthStatus, Any]:
    if isinstance(value, bool):
        return (
            HealthStatus.HEALTHY if value else HealthStatus.UNHEALTHY,
            None,
        )
    if isinstance(value, HealthCheckOutcome):
        return (
            _coerce_status(value.status, field_name="check result status"),
            _copy_detail(value.detail),
        )
    if isinstance(value, HealthCheckResult):
        return (
            _coerce_status(value.status, field_name="check result status"),
            _copy_detail(value.detail),
        )
    if isinstance(value, Mapping):
        if "status" in value:
            status = _coerce_status(value["status"], field_name="check result status")
        elif "healthy" in value:
            healthy = value["healthy"]
            if not isinstance(healthy, bool):
                raise HealthCheckValidationError(
                    "check result 'healthy' must be a boolean",
                    details={"field": "healthy", "value_type": type(healthy).__name__},
                )
            status = (
                HealthStatus.HEALTHY if healthy else HealthStatus.UNHEALTHY
            )
        else:
            status = HealthStatus.HEALTHY
        return status, _copy_detail(dict(value))
    if isinstance(value, tuple) and len(value) == 2:
        status_value, detail = value
        if isinstance(status_value, bool):
            status = (
                HealthStatus.HEALTHY
                if status_value
                else HealthStatus.UNHEALTHY
            )
        else:
            status = _coerce_status(status_value, field_name="check result status")
        return status, _copy_detail(detail)
    raise HealthCheckValidationError(
        "Health check must return bool, a mapping, (bool|status, detail), "
        "HealthCheckOutcome, or HealthCheckResult",
        details={"value_type": type(value).__name__},
    )


def _duration_since(started_at: float) -> float:
    return max(0.0, (perf_counter() - started_at) * 1000.0)


class HealthCheckRegistry:
    """Named health-check registry that isolates failures per check.

    Callables may return a :class:`bool`, a mapping containing optional
    ``status`` (``healthy``/``degraded``/``unhealthy``) or ``healthy`` plus any
    detail fields, a ``(bool|status, detail)`` tuple, or a rich outcome class.
    Exceptions and invalid return values are recorded as unhealthy results.
    """

    def __init__(self) -> None:
        self._lock = RLock()
        self._checks: dict[str, HealthCheckCallable] = {}

    def register(
        self,
        name: str,
        check: HealthCheckCallable,
        *,
        replace: bool = False,
    ) -> None:
        """Register a named callable, rejecting duplicates by default."""

        if not isinstance(name, str) or not name.strip():
            raise HealthCheckValidationError(
                "Health check name must be a non-empty string",
                details={"field": "name", "value": repr(name)},
            )
        if not callable(check):
            raise HealthCheckValidationError(
                "Health check must be callable",
                details={"field": "check", "value_type": type(check).__name__},
            )
        if not isinstance(replace, bool):
            raise HealthCheckValidationError(
                "replace must be a boolean",
                details={"field": "replace", "value_type": type(replace).__name__},
            )
        with self._lock:
            if name in self._checks and not replace:
                raise DuplicateHealthCheckError(name)
            self._checks[name] = check

    def unregister(self, name: str) -> bool:
        """Remove a check and return whether it was registered."""

        with self._lock:
            return self._checks.pop(name, None) is not None

    def clear(self) -> None:
        """Remove all registered checks."""

        with self._lock:
            self._checks.clear()

    def names(self) -> tuple[str, ...]:
        """Return registered check names in registration order."""

        with self._lock:
            return tuple(self._checks)

    def __len__(self) -> int:
        with self._lock:
            return len(self._checks)

    def run(self) -> HealthReport:
        """Run all checks in registration order and aggregate their status."""

        with self._lock:
            entries = tuple(self._checks.items())
        started_at = perf_counter()
        results = tuple(
            self._run_check(name, check)
            for name, check in entries
        )
        if any(result.status is HealthStatus.UNHEALTHY for result in results):
            overall = HealthStatus.UNHEALTHY
        elif any(result.status is HealthStatus.DEGRADED for result in results):
            overall = HealthStatus.DEGRADED
        else:
            overall = HealthStatus.HEALTHY
        return HealthReport(
            overall=overall,
            checks=results,
            duration_ms=_duration_since(started_at),
        )

    @staticmethod
    def _run_check(name: str, check: HealthCheckCallable) -> HealthCheckResult:
        started_at = perf_counter()
        try:
            raw_result = check()
            status, detail = _normalize_check_output(raw_result)
        except Exception as exc:
            duration_ms = _duration_since(started_at)
            error_type = type(exc).__name__
            message = str(exc)
            error = f"{error_type}: {message}" if message else error_type
            return HealthCheckResult(
                name=name,
                status=HealthStatus.UNHEALTHY,
                detail={"error": error, "error_type": error_type},
                duration_ms=duration_ms,
                error=error,
            )
        return HealthCheckResult(
            name=name,
            status=status,
            detail=detail,
            duration_ms=_duration_since(started_at),
        )


HealthCheck = HealthCheckRegistry


__all__ = [
    "HealthCheck",
    "HealthCheckOutcome",
    "HealthCheckRegistry",
    "HealthCheckResult",
    "HealthReport",
    "HealthStatus",
]
