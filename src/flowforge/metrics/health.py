"""Readiness and liveness health checks with TTL caching."""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from threading import Lock
from typing import Any

from .errors import (
    DuplicateHealthCheckError,
    HealthValidationError,
)

Clock = Callable[[], float]
_KINDS = frozenset({"readiness", "liveness"})
_STATUSES = frozenset({"up", "degraded", "down"})
_STATUS_ALIASES = {
    "up": "up",
    "ok": "up",
    "healthy": "up",
    "pass": "up",
    "degraded": "degraded",
    "warn": "degraded",
    "warning": "degraded",
    "down": "down",
    "fail": "down",
    "failed": "down",
    "error": "down",
}


@dataclass(frozen=True, slots=True)
class _RegisteredCheck:
    name: str
    check: Callable[[], Any]
    kind: str


@dataclass(frozen=True, slots=True)
class _CachedResult:
    checked_at: float
    result: dict[str, Any]


def _copy_result(result: dict[str, Any]) -> dict[str, Any]:
    copied = dict(result)
    copied["details"] = dict(result.get("details", {}))
    return copied


def _validate_nonnegative_finite(value: object, *, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise HealthValidationError(
            f"{field_name} must be a non-negative finite number",
            details={"field": field_name, "value": repr(value)},
        )
    number = float(value)
    if not math.isfinite(number) or number < 0.0:
        raise HealthValidationError(
            f"{field_name} must be a non-negative finite number",
            details={"field": field_name, "value": number},
        )
    return number


def _validate_clock(clock: object) -> Clock:
    if clock is None:
        return time.time
    if not callable(clock):
        raise HealthValidationError(
            "clock must be callable or None",
            details={"field": "clock", "value_type": type(clock).__name__},
        )
    return clock  # type: ignore[return-value]


def _clock_now(clock: Clock) -> float:
    value = clock()
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise HealthValidationError(
            "clock must return a finite number",
            details={"field": "clock", "value": repr(value)},
        )
    number = float(value)
    if not math.isfinite(number):
        raise HealthValidationError(
            "clock must return a finite number",
            details={"field": "clock", "value": number},
        )
    return number


def _normalize_status(raw: object, *, name: str) -> str:
    if not isinstance(raw, str):
        raise HealthValidationError(
            f"Health check {name!r} returned an invalid status",
            details={"name": name, "value": repr(raw)},
        )
    normalized = _STATUS_ALIASES.get(raw.strip().lower())
    if normalized is None:
        raise HealthValidationError(
            f"Health check {name!r} returned unknown status {raw!r}",
            details={"name": name, "status": raw},
        )
    return normalized


def _normalize_check_result(
    name: str,
    raw: object,
) -> tuple[str, str, dict[str, Any]]:
    if isinstance(raw, bool):
        return ("up" if raw else "down", "", {})
    if raw is None:
        return ("up", "", {})
    if isinstance(raw, str):
        return (_normalize_status(raw, name=name), "", {})
    if isinstance(raw, Mapping):
        if "status" in raw:
            status = _normalize_status(raw["status"], name=name)
        elif "healthy" in raw:
            healthy = raw["healthy"]
            if not isinstance(healthy, bool):
                raise HealthValidationError(
                    f"Health check {name!r} field 'healthy' must be a boolean",
                    details={"name": name, "value": repr(healthy)},
                )
            status = "up" if healthy else "down"
        elif "ok" in raw:
            healthy = raw["ok"]
            if not isinstance(healthy, bool):
                raise HealthValidationError(
                    f"Health check {name!r} field 'ok' must be a boolean",
                    details={"name": name, "value": repr(healthy)},
                )
            status = "up" if healthy else "down"
        else:
            status = "up"

        message = raw.get("message", "")
        if message is None:
            message = ""
        if not isinstance(message, str):
            message = str(message)

        raw_details = raw.get("details")
        if raw_details is None:
            details = {
                str(key): value
                for key, value in raw.items()
                if key not in {"status", "healthy", "ok", "message", "details"}
            }
        elif isinstance(raw_details, Mapping):
            details = dict(raw_details)
        else:
            details = {"value": raw_details}
        return (status, message, details)
    raise HealthValidationError(
        f"Health check {name!r} returned an unsupported result type",
        details={"name": name, "value_type": type(raw).__name__},
    )


class HealthRegistry:
    """Thread-safe registry of readiness and liveness checks."""

    def __init__(
        self,
        cache_ttl: float = 0.0,
        clock: Clock | None = None,
        *,
        ttl_seconds: float | None = None,
        ttl: float | None = None,
    ) -> None:
        normalized_ttl = _validate_nonnegative_finite(
            cache_ttl, field_name="cache_ttl"
        )
        alias_ttls = [
            _validate_nonnegative_finite(value, field_name="cache_ttl")
            for value in (ttl, ttl_seconds)
            if value is not None
        ]
        if len(alias_ttls) == 2 and alias_ttls[0] != alias_ttls[1]:
            raise HealthValidationError(
                "Conflicting cache TTL arguments",
                details={"ttl": ttl, "ttl_seconds": ttl_seconds},
            )
        if alias_ttls:
            if normalized_ttl != 0.0 and normalized_ttl != alias_ttls[0]:
                raise HealthValidationError(
                    "Conflicting cache TTL arguments",
                    details={"cache_ttl": normalized_ttl, "alias": alias_ttls[0]},
                )
            normalized_ttl = alias_ttls[0]
        self._cache_ttl = normalized_ttl
        self._clock = _validate_clock(clock)
        self._lock = Lock()
        self._checks: dict[str, _RegisteredCheck] = {}
        self._cache: dict[str, _CachedResult] = {}

    @property
    def cache_ttl(self) -> float:
        return self._cache_ttl

    @property
    def clock(self) -> Clock:
        return self._clock

    def register(
        self,
        name: str,
        check: Callable[[], Any],
        kind: str = "readiness",
    ) -> Callable[[], Any]:
        if not isinstance(name, str) or not name.strip():
            raise HealthValidationError(
                "Health check name must be a non-empty string",
                details={"field": "name", "value": repr(name)},
            )
        if not callable(check):
            raise HealthValidationError(
                "Health check must be callable",
                details={"name": name, "value_type": type(check).__name__},
            )
        if not isinstance(kind, str) or kind not in _KINDS:
            raise HealthValidationError(
                "kind must be 'readiness' or 'liveness'",
                details={"field": "kind", "value": repr(kind)},
            )
        registered = _RegisteredCheck(name=name, check=check, kind=kind)
        with self._lock:
            if name in self._checks:
                raise DuplicateHealthCheckError(name)
            self._checks[name] = registered
        return check

    def unregister(self, name: str) -> bool:
        with self._lock:
            removed = self._checks.pop(name, None) is not None
            self._cache.pop(name, None)
            return removed

    def names(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._checks))

    def clear(self) -> None:
        with self._lock:
            self._checks.clear()
            self._cache.clear()

    def __contains__(self, name: object) -> bool:
        if not isinstance(name, str):
            return False
        with self._lock:
            return name in self._checks

    def __len__(self) -> int:
        with self._lock:
            return len(self._checks)

    def _run_check(
        self,
        registered: _RegisteredCheck,
        checked_at: float,
    ) -> dict[str, Any]:
        try:
            raw = registered.check()
            status, message, details = _normalize_check_result(
                registered.name, raw
            )
        except Exception as error:
            status = "down"
            message = f"{type(error).__name__}: {error}"
            details = {"error_type": type(error).__name__}
        return {
            "name": registered.name,
            "kind": registered.kind,
            "status": status,
            "message": message,
            "details": details,
            "checked_at": checked_at,
            "cached": False,
        }

    def check_all(
        self,
        kind: str | None = None,
        *,
        refresh: bool = False,
    ) -> dict[str, Any]:
        if kind is not None and (not isinstance(kind, str) or kind not in _KINDS):
            raise HealthValidationError(
                "kind must be 'readiness', 'liveness', or None",
                details={"field": "kind", "value": repr(kind)},
            )

        with self._lock:
            selected = [
                registered
                for name, registered in sorted(self._checks.items())
                if kind is None or registered.kind == kind
            ]

        now = _clock_now(self._clock)
        checks: dict[str, dict[str, Any]] = {}
        updates: dict[str, _CachedResult] = {}

        for registered in selected:
            cached_result: dict[str, Any] | None = None
            if not refresh and self._cache_ttl > 0.0:
                with self._lock:
                    cached = self._cache.get(registered.name)
                if cached is not None and now - cached.checked_at < self._cache_ttl:
                    cached_result = _copy_result(cached.result)
                    cached_result["cached"] = True

            if cached_result is None:
                cached_result = self._run_check(registered, now)
                if self._cache_ttl > 0.0:
                    updates[registered.name] = _CachedResult(
                        checked_at=now,
                        result=_copy_result(cached_result),
                    )
            checks[registered.name] = cached_result

        if updates:
            with self._lock:
                self._cache.update(updates)

        counts = {"up": 0, "degraded": 0, "down": 0}
        for result in checks.values():
            counts[result["status"]] += 1
        if counts["down"]:
            overall = "down"
        elif counts["degraded"]:
            overall = "degraded"
        else:
            overall = "up"

        return {
            "status": overall,
            "checks": checks,
            "summary": {
                "total": len(checks),
                "up": counts["up"],
                "degraded": counts["degraded"],
                "down": counts["down"],
            },
            "checked_at": now,
        }

    def to_dict(
        self,
        kind: str | None = None,
        *,
        refresh: bool = False,
    ) -> dict[str, Any]:
        return self.check_all(kind, refresh=refresh)

    def check_readiness(self, *, refresh: bool = False) -> dict[str, Any]:
        return self.check_all("readiness", refresh=refresh)

    def check_liveness(self, *, refresh: bool = False) -> dict[str, Any]:
        return self.check_all("liveness", refresh=refresh)


__all__ = ["HealthRegistry"]
