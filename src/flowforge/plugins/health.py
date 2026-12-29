"""Synchronous plugin health checks and circuit-breaker support."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from .errors import PluginConflictError, PluginNotFoundError


class HealthStatus(StrEnum):
    """Normalized health state reported by a plugin check."""

    HEALTHY = "healthy"
    DEGRADED = "degraded"
    UNHEALTHY = "unhealthy"


class CircuitState(StrEnum):
    """State of a plugin's circuit breaker."""

    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


_HEALTH_STATUS_ALIASES: dict[str, HealthStatus] = {
    "healthy": HealthStatus.HEALTHY,
    "ok": HealthStatus.HEALTHY,
    "up": HealthStatus.HEALTHY,
    "ready": HealthStatus.HEALTHY,
    "pass": HealthStatus.HEALTHY,
    "passed": HealthStatus.HEALTHY,
    "success": HealthStatus.HEALTHY,
    "degraded": HealthStatus.DEGRADED,
    "warn": HealthStatus.DEGRADED,
    "warning": HealthStatus.DEGRADED,
    "partial": HealthStatus.DEGRADED,
    "unhealthy": HealthStatus.UNHEALTHY,
    "fail": HealthStatus.UNHEALTHY,
    "failed": HealthStatus.UNHEALTHY,
    "down": HealthStatus.UNHEALTHY,
    "error": HealthStatus.UNHEALTHY,
    "critical": HealthStatus.UNHEALTHY,
}


def _coerce_health_status(value: object) -> HealthStatus | None:
    """Convert a status-like value into a :class:`HealthStatus`.

    Returns ``None`` when the value cannot be interpreted as one of the
    supported health states.
    """

    if isinstance(value, HealthStatus):
        return value
    if isinstance(value, bool):
        return HealthStatus.HEALTHY if value else HealthStatus.UNHEALTHY
    if isinstance(value, str):
        normalized = value.strip().lower().replace("-", "_").replace(" ", "_")
        return _HEALTH_STATUS_ALIASES.get(normalized)
    return None


def _coerce_circuit_state(value: object) -> CircuitState:
    """Convert a circuit-state-like value into a :class:`CircuitState`."""

    if isinstance(value, CircuitState):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower().replace("-", "_").replace(" ", "_")
        try:
            return CircuitState(normalized)
        except ValueError as exc:
            raise ValueError(f"Unsupported circuit state: {value!r}") from exc
    raise ValueError(f"Unsupported circuit state: {value!r}")


@dataclass(frozen=True, slots=True, init=False)
class HealthCheckResult:
    """Result of one health check or externally recorded health report.

    Attributes:
        plugin: Name of the checked plugin.
        status: Normalized health status (healthy, degraded, or unhealthy).
        latency_ms: Check duration in milliseconds.
        message: Human-readable detail about the result.
        checked_at: Timestamp emitted by the monitor clock.
        circuit_state: Circuit-breaker state after the check.
        remaining_cooldown: Remaining circuit cooldown in seconds.
        skipped: Whether execution was skipped because the circuit was open.
        error_type: Exception type name when a callback raised an error.
        error_message: Exception message when a callback raised an error.
    """

    plugin: str
    status: HealthStatus
    latency_ms: float
    message: str
    checked_at: float
    circuit_state: CircuitState
    remaining_cooldown: float
    skipped: bool
    error_type: str | None
    error_message: str | None

    def __init__(
        self,
        plugin: str | None = None,
        status: HealthStatus | str | bool = HealthStatus.HEALTHY,
        latency_ms: float = 0.0,
        message: str = "",
        checked_at: float | None = None,
        circuit_state: CircuitState | str = CircuitState.CLOSED,
        remaining_cooldown: float = 0.0,
        skipped: bool = False,
        error_type: str | None = None,
        error_message: str | None = None,
        *,
        plugin_name: str | None = None,
        timestamp: float | None = None,
        cooldown_remaining: float | None = None,
    ) -> None:
        """Initialize a health check result.

        ``plugin_name``, ``timestamp``, and ``cooldown_remaining`` are accepted
        as keyword aliases for compatibility with callers using those names.
        """

        if plugin is None and plugin_name is None:
            raise ValueError("plugin or plugin_name is required")
        if plugin is not None and plugin_name is not None and plugin != plugin_name:
            raise ValueError("plugin and plugin_name must refer to the same value")
        resolved_plugin = plugin if plugin is not None else plugin_name
        assert resolved_plugin is not None

        coerced_status = _coerce_health_status(status)
        if coerced_status is None:
            raise ValueError(f"Unsupported health status: {status!r}")
        coerced_circuit = _coerce_circuit_state(circuit_state)

        resolved_checked_at = 0.0
        if checked_at is not None:
            resolved_checked_at = float(checked_at)
        if timestamp is not None:
            if checked_at is not None and float(timestamp) != resolved_checked_at:
                raise ValueError("checked_at and timestamp must match when both are provided")
            resolved_checked_at = float(timestamp)

        resolved_remaining = float(remaining_cooldown)
        if cooldown_remaining is not None:
            if resolved_remaining != 0.0 and float(cooldown_remaining) != resolved_remaining:
                raise ValueError(
                    "remaining_cooldown and cooldown_remaining must match when both are provided"
                )
            resolved_remaining = float(cooldown_remaining)

        object.__setattr__(self, "plugin", resolved_plugin)
        object.__setattr__(self, "status", coerced_status)
        object.__setattr__(self, "latency_ms", float(latency_ms))
        object.__setattr__(self, "message", str(message))
        object.__setattr__(self, "checked_at", resolved_checked_at)
        object.__setattr__(self, "circuit_state", coerced_circuit)
        object.__setattr__(self, "remaining_cooldown", resolved_remaining)
        object.__setattr__(self, "skipped", bool(skipped))
        object.__setattr__(self, "error_type", error_type)
        object.__setattr__(self, "error_message", error_message)

    @property
    def plugin_name(self) -> str:
        """Alias for :attr:`plugin`."""

        return self.plugin

    @property
    def timestamp(self) -> float:
        """Alias for :attr:`checked_at`."""

        return self.checked_at

    @property
    def cooldown_remaining(self) -> float:
        """Alias for :attr:`remaining_cooldown` in seconds."""

        return self.remaining_cooldown

    @property
    def remaining_cooldown_ms(self) -> float:
        """Remaining circuit cooldown in milliseconds."""

        return self.remaining_cooldown * 1000.0

    @property
    def healthy(self) -> bool:
        """Whether the result status is healthy."""

        return self.status is HealthStatus.HEALTHY

    @property
    def degraded(self) -> bool:
        """Whether the result status is degraded."""

        return self.status is HealthStatus.DEGRADED

    @property
    def unhealthy(self) -> bool:
        """Whether the result status is unhealthy."""

        return self.status is HealthStatus.UNHEALTHY

    @property
    def circuit_open(self) -> bool:
        """Whether the circuit was open when this result was produced."""

        return self.circuit_state is CircuitState.OPEN

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-friendly dictionary representation of the result."""

        return {
            "plugin": self.plugin,
            "plugin_name": self.plugin,
            "status": self.status.value,
            "latency_ms": self.latency_ms,
            "message": self.message,
            "checked_at": self.checked_at,
            "timestamp": self.checked_at,
            "circuit_state": self.circuit_state.value,
            "remaining_cooldown": self.remaining_cooldown,
            "remaining_cooldown_ms": self.remaining_cooldown_ms,
            "skipped": self.skipped,
            "error_type": self.error_type,
            "error_message": self.error_message,
        }


class HealthCheckReport(list[HealthCheckResult]):
    """Ordered collection of results returned by ``run_checks``.

    Results can be accessed by position, by iteration, or by plugin name. The
    extra mapping-style helpers make it convenient to inspect checks without
    losing their registration order.
    """

    def __getitem__(
        self, key: int | slice | str
    ) -> HealthCheckResult | list[HealthCheckResult]:
        """Return a result by index, slice, or plugin name."""

        if isinstance(key, str):
            for result in self:
                if result.plugin == key:
                    return result
            raise KeyError(key)
        return super().__getitem__(key)

    def __contains__(self, item: object) -> bool:
        """Check for a result object or a plugin name."""

        if isinstance(item, str):
            return any(result.plugin == item for result in self)
        return super().__contains__(item)

    def get(
        self, plugin: str, default: HealthCheckResult | None = None
    ) -> HealthCheckResult | None:
        """Return the result for ``plugin`` or ``default`` when absent."""

        try:
            result = self[plugin]
        except KeyError:
            return default
        assert isinstance(result, HealthCheckResult)
        return result

    def keys(self) -> list[str]:
        """Return plugin names in check order."""

        return [result.plugin for result in self]

    def values(self) -> list[HealthCheckResult]:
        """Return a list of results in check order."""

        return list(self)

    def items(self) -> list[tuple[str, HealthCheckResult]]:
        """Return ``(plugin, result)`` pairs in check order."""

        return [(result.plugin, result) for result in self]

    def by_plugin(self) -> dict[str, HealthCheckResult]:
        """Return results keyed by plugin name."""

        return {result.plugin: result for result in self}


class PluginHealthStatus(dict[str, Any]):
    """Snapshot of a plugin's current health and circuit state.

    The snapshot supports both dictionary-style and attribute-style access.
    Comparing it to a string matches either its health status or its circuit
    state.
    """

    def __init__(
        self,
        *,
        plugin: str,
        status: HealthStatus,
        circuit_state: CircuitState,
        consecutive_failures: int,
        remaining_cooldown: float,
        last_result: HealthCheckResult | None,
        last_checked_at: float | None,
    ) -> None:
        """Create a plugin health status snapshot."""

        super().__init__(
            plugin=plugin,
            plugin_name=plugin,
            status=status,
            circuit_state=circuit_state,
            consecutive_failures=consecutive_failures,
            remaining_cooldown=remaining_cooldown,
            cooldown_remaining=remaining_cooldown,
            remaining_cooldown_ms=remaining_cooldown * 1000.0,
            last_result=last_result,
            last_checked_at=last_checked_at,
            healthy=status is HealthStatus.HEALTHY and circuit_state is not CircuitState.OPEN,
            open=circuit_state is CircuitState.OPEN,
            circuit_open=circuit_state is CircuitState.OPEN,
            half_open=circuit_state is CircuitState.HALF_OPEN,
        )

    def __getattr__(self, name: str) -> Any:
        """Expose mapping entries as attributes."""

        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc

    def __eq__(self, other: object) -> bool:
        """Compare snapshots or match a health/circuit state string."""

        if isinstance(other, str):
            return other in {self["status"].value, self["circuit_state"].value}
        return super().__eq__(other)

    __hash__ = None


class HealthSummary(dict[str, Any]):
    """Aggregate health summary across every registered plugin.

    The summary supports both dictionary-style and attribute-style access. An
    overall monitor is healthy when no plugin is unhealthy and no circuit is
    open; degraded plugins are counted but do not make the monitor unhealthy.
    """

    def __init__(
        self,
        *,
        healthy: bool,
        total: int,
        counts: Mapping[str, int],
        open_plugins: list[str],
        half_open_plugins: list[str],
        unhealthy_plugins: list[str],
        degraded_plugins: list[str],
        plugins: Mapping[str, PluginHealthStatus],
    ) -> None:
        """Create an aggregate health summary."""

        status_counts = {
            "healthy": int(counts.get("healthy", 0)),
            "degraded": int(counts.get("degraded", 0)),
            "unhealthy": int(counts.get("unhealthy", 0)),
        }
        super().__init__(
            healthy=healthy,
            total=total,
            plugin_count=total,
            counts=status_counts,
            status_counts=status_counts,
            open_plugins=open_plugins,
            circuit_open_plugins=open_plugins,
            half_open_plugins=half_open_plugins,
            unhealthy_plugins=unhealthy_plugins,
            degraded_plugins=degraded_plugins,
            plugins=dict(plugins),
        )

    def __getattr__(self, name: str) -> Any:
        """Expose mapping entries as attributes."""

        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


@dataclass
class _PluginEntry:
    """Mutable per-plugin monitoring state protected by the monitor lock."""

    plugin: str
    callback: Callable[[], Any]
    circuit_state: CircuitState = CircuitState.CLOSED
    consecutive_failures: int = 0
    opened_at: float | None = None
    half_open_probe: bool = False
    last_status: HealthStatus = HealthStatus.HEALTHY
    last_result: HealthCheckResult | None = None
    last_checked_at: float | None = None


class PluginHealthMonitor:
    """Run plugin health callbacks with exception isolation and circuit breaking.

    Each registered plugin has a synchronous callback returning a health
    outcome. Consecutive failures open a per-plugin circuit; checks are skipped
    during its cooldown, after which one half-open probe is allowed. The monitor
    is safe to use from multiple threads.
    """

    def __init__(
        self,
        failure_threshold: int = 3,
        cooldown_seconds: float = 30.0,
        clock: Callable[[], float] | None = None,
        *,
        threshold: int | None = None,
        cooldown: float | None = None,
    ) -> None:
        """Initialize the monitor.

        Args:
            failure_threshold: Consecutive failures needed to open a circuit.
            cooldown_seconds: Seconds a circuit remains open before a probe.
            clock: Callable returning timestamps in seconds. Defaults to
                :func:`time.monotonic`.
            threshold: Optional alias for ``failure_threshold``.
            cooldown: Optional alias for ``cooldown_seconds``.
        """

        if threshold is not None:
            failure_threshold = threshold
        if cooldown is not None:
            cooldown_seconds = cooldown
        if isinstance(failure_threshold, bool) or not isinstance(failure_threshold, int):
            raise TypeError("failure_threshold must be an integer")
        if failure_threshold < 1:
            raise ValueError("failure_threshold must be at least 1")
        if isinstance(cooldown_seconds, bool) or not isinstance(cooldown_seconds, (int, float)):
            raise TypeError("cooldown_seconds must be a number")
        if cooldown_seconds < 0:
            raise ValueError("cooldown_seconds must be non-negative")
        if clock is not None and not callable(clock):
            raise TypeError("clock must be callable")

        self._failure_threshold = failure_threshold
        self._cooldown_seconds = float(cooldown_seconds)
        self._clock: Callable[[], float] = clock if clock is not None else time.monotonic
        self._entries: dict[str, _PluginEntry] = {}
        self._lock = threading.RLock()

    @property
    def failure_threshold(self) -> int:
        """Configured consecutive-failure threshold."""

        return self._failure_threshold

    @property
    def cooldown_seconds(self) -> float:
        """Configured circuit cooldown in seconds."""

        return self._cooldown_seconds

    @property
    def plugins(self) -> tuple[str, ...]:
        """Registered plugin names in registration order."""

        with self._lock:
            return tuple(self._entries)

    def register(self, plugin: str, check: Callable[[], Any]) -> None:
        """Register a synchronous health-check callback for ``plugin``.

        Args:
            plugin: Non-empty plugin name.
            check: Zero-argument callable returning a health outcome.

        Raises:
            TypeError: If the name or callback has an invalid type.
            ValueError: If the plugin name is empty.
            PluginConflictError: If the plugin is already registered.
        """

        self._validate_plugin_name(plugin)
        if not callable(check):
            raise TypeError("health check callback must be callable")
        with self._lock:
            if plugin in self._entries:
                raise PluginConflictError(plugin)
            self._entries[plugin] = _PluginEntry(plugin=plugin, callback=check)

    register_plugin = register

    def unregister(self, plugin: str) -> None:
        """Remove a registered plugin and its health state.

        Raises:
            PluginNotFoundError: If the plugin is not registered.
        """

        with self._lock:
            if plugin not in self._entries:
                raise PluginNotFoundError(plugin)
            del self._entries[plugin]

    unregister_plugin = unregister

    def run_checks(self) -> HealthCheckReport:
        """Run every registered plugin's check once.

        Callback exceptions and malformed return values are isolated per plugin
        and recorded as unhealthy results. Plugins whose circuit is open skip
        execution during cooldown and report the remaining cooldown. After the
        cooldown, one half-open probe is allowed through.

        Returns:
            Ordered results keyed additionally by plugin name.
        """

        with self._lock:
            plugin_names = tuple(self._entries)

        report = HealthCheckReport()
        for plugin in plugin_names:
            result = self._run_one(plugin)
            if result is not None:
                report.append(result)
        return report

    def record_success(
        self,
        plugin: str,
        latency_ms: float = 0.0,
        message: str = "",
        *,
        checked_at: float | None = None,
    ) -> HealthCheckResult:
        """Record an externally observed success for ``plugin``.

        A success closes the circuit, clears consecutive failures, and resets
        cooldown tracking.

        Raises:
            PluginNotFoundError: If the plugin is not registered.
            ValueError: If ``latency_ms`` is negative.
        """

        latency = float(latency_ms)
        if latency < 0:
            raise ValueError("latency_ms must be non-negative")
        with self._lock:
            entry = self._require_entry(plugin)
            now = self._read_clock() if checked_at is None else float(checked_at)
            entry.circuit_state = CircuitState.CLOSED
            entry.consecutive_failures = 0
            entry.opened_at = None
            entry.half_open_probe = False
            result = HealthCheckResult(
                plugin=plugin,
                status=HealthStatus.HEALTHY,
                latency_ms=latency,
                message=message,
                checked_at=now,
                circuit_state=CircuitState.CLOSED,
                remaining_cooldown=0.0,
            )
            self._store_result(entry, result, HealthStatus.HEALTHY, now)
            return result

    def record_failure(
        self,
        plugin: str,
        error: str | BaseException | None = None,
        *,
        message: str | None = None,
        latency_ms: float = 0.0,
        checked_at: float | None = None,
        error_type: str | None = None,
        error_message: str | None = None,
    ) -> HealthCheckResult:
        """Record an externally observed failure for ``plugin``.

        Consecutive failures open the circuit once the configured threshold is
        reached. Failures while half-open immediately reopen and reset the
        cooldown.

        Args:
            plugin: Registered plugin name.
            error: Optional exception or string describing the failure.
            message: Optional explicit result message.
            latency_ms: Failure report latency in milliseconds.
            checked_at: Optional explicit timestamp; defaults to the clock.
            error_type: Optional explicit error type name.
            error_message: Optional explicit error detail.

        Raises:
            PluginNotFoundError: If the plugin is not registered.
            ValueError: If ``latency_ms`` is negative.
        """

        latency = float(latency_ms)
        if latency < 0:
            raise ValueError("latency_ms must be non-negative")

        detail = error_message
        if isinstance(error, BaseException):
            if error_type is None:
                error_type = type(error).__name__
            if detail is None:
                detail = str(error)
        elif isinstance(error, str):
            if detail is None:
                detail = error
        elif error is not None and detail is None:
            detail = str(error)

        if message is None:
            if error_type and detail:
                message = f"{error_type}: {detail}"
            elif error_type:
                message = error_type
            elif detail:
                message = detail
            else:
                message = "Health check failed"

        with self._lock:
            entry = self._require_entry(plugin)
            now = self._read_clock() if checked_at is None else float(checked_at)
            entry.consecutive_failures += 1
            if entry.circuit_state is CircuitState.OPEN:
                entry.opened_at = now
            elif entry.circuit_state is CircuitState.HALF_OPEN:
                entry.circuit_state = CircuitState.OPEN
                entry.opened_at = now
            elif entry.consecutive_failures >= self._failure_threshold:
                entry.circuit_state = CircuitState.OPEN
                entry.opened_at = now
            entry.half_open_probe = False

            remaining = (
                self._cooldown_seconds
                if entry.circuit_state is CircuitState.OPEN
                else 0.0
            )
            result = HealthCheckResult(
                plugin=plugin,
                status=HealthStatus.UNHEALTHY,
                latency_ms=latency,
                message=message,
                checked_at=now,
                circuit_state=entry.circuit_state,
                remaining_cooldown=remaining,
                error_type=error_type,
                error_message=detail,
            )
            self._store_result(entry, result, HealthStatus.UNHEALTHY, now)
            return result

    def status(self, plugin: str) -> PluginHealthStatus:
        """Return the current health and circuit snapshot for ``plugin``.

        Raises:
            PluginNotFoundError: If the plugin is not registered.
        """

        with self._lock:
            entry = self._require_entry(plugin)
            remaining = 0.0
            if entry.circuit_state is CircuitState.OPEN:
                remaining = self._remaining_cooldown(entry, self._read_clock())
            return PluginHealthStatus(
                plugin=entry.plugin,
                status=entry.last_status,
                circuit_state=entry.circuit_state,
                consecutive_failures=entry.consecutive_failures,
                remaining_cooldown=remaining,
                last_result=entry.last_result,
                last_checked_at=entry.last_checked_at,
            )

    get_status = status

    def summary(self) -> HealthSummary:
        """Return aggregate counts, open circuits, and overall health.

        The overall ``healthy`` flag is false when any plugin is unhealthy or
        any circuit is open. Degraded plugins are counted but do not by
        themselves make the overall monitor unhealthy.
        """

        with self._lock:
            now: float | None = None
            counts = {"healthy": 0, "degraded": 0, "unhealthy": 0}
            open_plugins: list[str] = []
            half_open_plugins: list[str] = []
            unhealthy_plugins: list[str] = []
            degraded_plugins: list[str] = []
            plugin_statuses: dict[str, PluginHealthStatus] = {}

            for name, entry in self._entries.items():
                counts[entry.last_status.value] += 1
                if entry.last_status is HealthStatus.UNHEALTHY:
                    unhealthy_plugins.append(name)
                elif entry.last_status is HealthStatus.DEGRADED:
                    degraded_plugins.append(name)

                remaining = 0.0
                if entry.circuit_state is CircuitState.OPEN:
                    if now is None:
                        now = self._read_clock()
                    remaining = self._remaining_cooldown(entry, now)
                    open_plugins.append(name)
                elif entry.circuit_state is CircuitState.HALF_OPEN:
                    half_open_plugins.append(name)

                plugin_statuses[name] = PluginHealthStatus(
                    plugin=name,
                    status=entry.last_status,
                    circuit_state=entry.circuit_state,
                    consecutive_failures=entry.consecutive_failures,
                    remaining_cooldown=remaining,
                    last_result=entry.last_result,
                    last_checked_at=entry.last_checked_at,
                )

            overall_healthy = not unhealthy_plugins and not open_plugins
            return HealthSummary(
                healthy=overall_healthy,
                total=len(self._entries),
                counts=counts,
                open_plugins=open_plugins,
                half_open_plugins=half_open_plugins,
                unhealthy_plugins=unhealthy_plugins,
                degraded_plugins=degraded_plugins,
                plugins=plugin_statuses,
            )

    get_summary = summary

    def _run_one(self, plugin: str) -> HealthCheckResult | None:
        """Execute or skip one plugin check and update its circuit state."""

        with self._lock:
            entry = self._entries.get(plugin)
            if entry is None:
                return None

            started_at = self._read_clock()
            probe = False
            if entry.circuit_state is CircuitState.OPEN:
                remaining = self._remaining_cooldown(entry, started_at)
                if remaining > 0.0:
                    result = HealthCheckResult(
                        plugin=plugin,
                        status=HealthStatus.UNHEALTHY,
                        latency_ms=0.0,
                        message=(
                            "Circuit open; skipped health check "
                            f"({remaining:.3f}s cooldown remaining)"
                        ),
                        checked_at=started_at,
                        circuit_state=CircuitState.OPEN,
                        remaining_cooldown=remaining,
                        skipped=True,
                    )
                    self._store_result(entry, result, HealthStatus.UNHEALTHY, started_at)
                    return result
                entry.circuit_state = CircuitState.HALF_OPEN
                entry.half_open_probe = True
                probe = True
            elif entry.circuit_state is CircuitState.HALF_OPEN:
                if entry.half_open_probe:
                    result = HealthCheckResult(
                        plugin=plugin,
                        status=HealthStatus.UNHEALTHY,
                        latency_ms=0.0,
                        message="Circuit half-open; probe already in progress",
                        checked_at=started_at,
                        circuit_state=CircuitState.HALF_OPEN,
                        remaining_cooldown=0.0,
                        skipped=True,
                    )
                    self._store_result(entry, result, HealthStatus.UNHEALTHY, started_at)
                    return result
                entry.half_open_probe = True
                probe = True

            callback = entry.callback

        status: HealthStatus
        message: str
        error_type: str | None
        error_message: str | None
        try:
            raw_outcome = callback()
        except Exception as exc:
            status = HealthStatus.UNHEALTHY
            error_type = type(exc).__name__
            error_message = str(exc)
            message = (
                f"{error_type}: {error_message}" if error_message else error_type
            )
        else:
            try:
                status, message, error_type, error_message = self._normalize_outcome(
                    raw_outcome
                )
            except Exception as exc:
                status = HealthStatus.UNHEALTHY
                error_type = type(exc).__name__
                error_message = str(exc)
                message = (
                    f"Invalid health check result ({error_type}: {error_message})"
                    if error_message
                    else f"Invalid health check result ({error_type})"
                )

        finished_at = self._read_clock()
        latency_ms = max(0.0, (finished_at - started_at) * 1000.0)

        with self._lock:
            current = self._entries.get(plugin)
            if current is not entry:
                return HealthCheckResult(
                    plugin=plugin,
                    status=status,
                    latency_ms=latency_ms,
                    message=message,
                    checked_at=finished_at,
                    circuit_state=CircuitState.CLOSED,
                    remaining_cooldown=0.0,
                    skipped=False,
                    error_type=error_type,
                    error_message=error_message,
                )

            failed = status is HealthStatus.UNHEALTHY
            if failed:
                entry.consecutive_failures += 1
                if entry.circuit_state is CircuitState.HALF_OPEN:
                    entry.circuit_state = CircuitState.OPEN
                    entry.opened_at = finished_at
                elif (
                    entry.circuit_state is CircuitState.CLOSED
                    and entry.consecutive_failures >= self._failure_threshold
                ):
                    entry.circuit_state = CircuitState.OPEN
                    entry.opened_at = finished_at
                elif entry.circuit_state is CircuitState.OPEN:
                    entry.opened_at = finished_at
                if probe:
                    entry.half_open_probe = False
            else:
                if entry.circuit_state is CircuitState.HALF_OPEN and probe:
                    entry.circuit_state = CircuitState.CLOSED
                    entry.opened_at = None
                    entry.consecutive_failures = 0
                elif entry.circuit_state is CircuitState.CLOSED:
                    entry.consecutive_failures = 0
                    entry.opened_at = None
                if probe:
                    entry.half_open_probe = False

            remaining = (
                self._remaining_cooldown(entry, finished_at)
                if entry.circuit_state is CircuitState.OPEN
                else 0.0
            )
            result = HealthCheckResult(
                plugin=plugin,
                status=status,
                latency_ms=latency_ms,
                message=message,
                checked_at=finished_at,
                circuit_state=entry.circuit_state,
                remaining_cooldown=remaining,
                skipped=False,
                error_type=error_type,
                error_message=error_message,
            )
            self._store_result(entry, result, status, finished_at)
            return result

    @staticmethod
    def _validate_plugin_name(plugin: str) -> None:
        """Validate that a plugin name is a non-empty string."""

        if not isinstance(plugin, str):
            raise TypeError("plugin name must be a string")
        if not plugin.strip():
            raise ValueError("plugin name must not be empty")

    def _require_entry(self, plugin: str) -> _PluginEntry:
        """Return the state entry for ``plugin`` or raise a clear error."""

        entry = self._entries.get(plugin)
        if entry is None:
            raise PluginNotFoundError(plugin)
        return entry

    def _read_clock(self) -> float:
        """Read the configured clock under the monitor lock."""

        with self._lock:
            return float(self._clock())

    def _remaining_cooldown(self, entry: _PluginEntry, now: float) -> float:
        """Return remaining cooldown seconds for an open circuit."""

        if entry.opened_at is None:
            return self._cooldown_seconds
        return max(0.0, entry.opened_at + self._cooldown_seconds - now)

    @staticmethod
    def _store_result(
        entry: _PluginEntry,
        result: HealthCheckResult,
        status: HealthStatus,
        checked_at: float,
    ) -> None:
        """Persist the latest result on a plugin state entry."""

        entry.last_status = status
        entry.last_result = result
        entry.last_checked_at = checked_at

    @staticmethod
    def _normalize_outcome(
        raw_outcome: Any,
    ) -> tuple[HealthStatus, str, str | None, str | None]:
        """Normalize supported callback return formats into a health outcome."""

        if raw_outcome is None:
            return HealthStatus.HEALTHY, "", None, None

        if isinstance(raw_outcome, HealthCheckResult):
            status = _coerce_health_status(raw_outcome.status)
            if status is None:
                return (
                    HealthStatus.UNHEALTHY,
                    f"Invalid health status: {raw_outcome.status!r}",
                    "InvalidHealthStatus",
                    str(raw_outcome.status),
                )
            return (
                status,
                raw_outcome.message,
                raw_outcome.error_type,
                raw_outcome.error_message,
            )

        if isinstance(raw_outcome, HealthStatus):
            return raw_outcome, "", None, None

        if isinstance(raw_outcome, str):
            status = _coerce_health_status(raw_outcome)
            if status is None:
                return (
                    HealthStatus.UNHEALTHY,
                    f"Invalid health status: {raw_outcome!r}",
                    "InvalidHealthStatus",
                    raw_outcome,
                )
            return status, "", None, None

        if isinstance(raw_outcome, bool):
            if raw_outcome:
                return HealthStatus.HEALTHY, "", None, None
            return HealthStatus.UNHEALTHY, "Health check reported unhealthy", None, None

        if isinstance(raw_outcome, tuple) and len(raw_outcome) == 2:
            status = _coerce_health_status(raw_outcome[0])
            if status is None:
                return (
                    HealthStatus.UNHEALTHY,
                    f"Invalid health status: {raw_outcome[0]!r}",
                    "InvalidHealthStatus",
                    str(raw_outcome[0]),
                )
            message = "" if raw_outcome[1] is None else str(raw_outcome[1])
            return status, message, None, None

        if isinstance(raw_outcome, Mapping):
            status_value = raw_outcome.get("status")
            if status_value is None and "healthy" in raw_outcome:
                status = (
                    HealthStatus.HEALTHY
                    if bool(raw_outcome["healthy"])
                    else HealthStatus.UNHEALTHY
                )
            else:
                status = _coerce_health_status(status_value)
                if status is None:
                    return (
                        HealthStatus.UNHEALTHY,
                        f"Invalid health status: {status_value!r}",
                        "InvalidHealthStatus",
                        str(status_value),
                    )
            raw_message = raw_outcome.get("message", "")
            raw_error_type = raw_outcome.get("error_type")
            raw_error_message = raw_outcome.get("error_message")
            return (
                status,
                "" if raw_message is None else str(raw_message),
                None if raw_error_type is None else str(raw_error_type),
                None if raw_error_message is None else str(raw_error_message),
            )

        status_attribute = getattr(raw_outcome, "status", None)
        if status_attribute is not None:
            status = _coerce_health_status(status_attribute)
            if status is None:
                return (
                    HealthStatus.UNHEALTHY,
                    f"Invalid health status: {status_attribute!r}",
                    "InvalidHealthStatus",
                    str(status_attribute),
                )
            message_attribute = getattr(raw_outcome, "message", "")
            return (
                status,
                "" if message_attribute is None else str(message_attribute),
                None,
                None,
            )

        return (
            HealthStatus.UNHEALTHY,
            f"Unsupported health check result type: {type(raw_outcome).__name__}",
            "InvalidHealthCheckResult",
            repr(raw_outcome),
        )


__all__ = [
    "CircuitState",
    "HealthCheckReport",
    "HealthCheckResult",
    "HealthStatus",
    "HealthSummary",
    "PluginHealthMonitor",
    "PluginHealthStatus",
]
