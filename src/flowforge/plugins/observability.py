"""Thread-safe plugin metrics, structured event logs, and Prometheus export."""

from __future__ import annotations

import math
import re
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from threading import RLock
from typing import Any, NoReturn, TypeAlias

EventTimestamp: TypeAlias = datetime | str | float | int
EventClock: TypeAlias = Callable[[], EventTimestamp]
MetricNumber: TypeAlias = int | float

_MASKED_VALUE = "***"
_SENSITIVE_KEY_FRAGMENTS: tuple[str, ...] = (
    "password", "passwd", "passphrase", "secret", "token", "apikey",
    "authorization", "credential", "privatekey", "accesskey", "cookie",
)
_PROMETHEUS_NAMESPACE = "flowforge_plugin"
_INVALID_METRIC_CHARACTERS = re.compile(r"[^a-z0-9_]+")
_REPEATED_UNDERSCORES = re.compile(r"_+")


class _FrozenDict(dict[str, Any]):
    """Dictionary subclass that rejects every mutation operation."""
    __slots__ = ()

    @staticmethod
    def _immutable(*args: Any, **kwargs: Any) -> NoReturn:
        raise TypeError("mapping is immutable")

    __setitem__ = __delitem__ = __ior__ = _immutable
    clear = pop = popitem = setdefault = update = _immutable


class _FrozenList(list[Any]):
    """List subclass that rejects every mutation operation."""
    __slots__ = ()

    @staticmethod
    def _immutable(*args: Any, **kwargs: Any) -> NoReturn:
        raise TypeError("list is immutable")

    __setitem__ = __delitem__ = __iadd__ = __imul__ = _immutable
    append = clear = extend = insert = pop = _immutable
    remove = reverse = sort = _immutable


def _is_sensitive_key(key: str) -> bool:
    compact = "".join(character for character in key.casefold() if character.isalnum())
    return any(fragment in compact for fragment in _SENSITIVE_KEY_FRAGMENTS)


def _freeze_redacted(value: Any, *, active: set[int] | None = None) -> Any:
    """Return a deep copy with sensitive keys masked and containers frozen."""
    active_ids = set() if active is None else active
    if isinstance(value, Mapping):
        object_id = id(value)
        if object_id in active_ids:
            return "<circular>"
        active_ids.add(object_id)
        try:
            sanitized: dict[str, Any] = {}
            for raw_key, nested in value.items():
                key = raw_key if isinstance(raw_key, str) else str(raw_key)
                sanitized[key] = (
                    _MASKED_VALUE if _is_sensitive_key(key)
                    else _freeze_redacted(nested, active=active_ids)
                )
            return _FrozenDict(sanitized)
        finally:
            active_ids.remove(object_id)
    if isinstance(value, (list, tuple, set, frozenset)):
        object_id = id(value)
        if object_id in active_ids:
            return "<circular>"
        active_ids.add(object_id)
        try:
            items = [_freeze_redacted(item, active=active_ids) for item in value]
            return _FrozenList(items) if isinstance(value, list) else tuple(items)
        finally:
            active_ids.remove(object_id)
    return value


def _validate_text(value: object, field_name: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a string")
    if not value.strip():
        raise ValueError(f"{field_name} must not be blank")
    return value


def _validate_metric_number(value: object, field_name: str) -> MetricNumber:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{field_name} must be a number")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{field_name} must be finite")
    if value < 0:
        raise ValueError(f"{field_name} must be non-negative")
    return value


def _validate_duration_ms(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError("duration_ms must be a number")
    duration = float(value)
    if not math.isfinite(duration):
        raise ValueError("duration_ms must be finite")
    if duration < 0:
        raise ValueError("duration_ms must be non-negative")
    return duration


def _validate_capacity(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError("max_events must be an integer")
    if value < 1:
        raise ValueError("max_events must be at least 1")
    return value


@dataclass(slots=True)
class _DurationStats:
    count: int = 0
    total: float = 0.0
    maximum: float = 0.0


@dataclass(slots=True)
class _PluginMetricState:
    counters: dict[str, MetricNumber] = field(default_factory=dict)
    errors: dict[str, int] = field(default_factory=dict)
    durations: dict[str, _DurationStats] = field(default_factory=dict)


class PluginMetrics:
    """Thread-safe per-plugin counters, errors, and duration statistics.

    All mutation methods validate their inputs before updating state under an
    internal re-entrant lock. :meth:`snapshot` returns a deeply read-only dict
    whose nested mappings cannot mutate the live registry.
    """

    __slots__ = ("_lock", "_plugins")

    def __init__(self) -> None:
        """Create an empty plugin metrics store."""
        self._lock = RLock()
        self._plugins: dict[str, _PluginMetricState] = {}

    def increment(
        self,
        plugin: str,
        metric: str,
        amount: MetricNumber = 1,
    ) -> MetricNumber:
        """Increment ``metric`` for ``plugin`` by a non-negative amount."""
        validated_plugin = _validate_text(plugin, "plugin")
        validated_metric = _validate_text(metric, "metric")
        validated_amount = _validate_metric_number(amount, "amount")
        with self._lock:
            state = self._state_locked(validated_plugin)
            value = state.counters.get(validated_metric, 0) + validated_amount
            state.counters[validated_metric] = value
            return value

    def record_duration(
        self,
        plugin: str,
        operation: str,
        duration_ms: MetricNumber,
    ) -> None:
        """Record one duration observation in milliseconds for ``operation``."""
        validated_plugin = _validate_text(plugin, "plugin")
        validated_operation = _validate_text(operation, "operation")
        duration = _validate_duration_ms(duration_ms)
        with self._lock:
            state = self._state_locked(validated_plugin)
            stats = state.durations.get(validated_operation)
            if stats is None:
                stats = _DurationStats()
                state.durations[validated_operation] = stats
            stats.count += 1
            stats.total += duration
            stats.maximum = max(stats.maximum, duration)

    def record_error(self, plugin: str, error_type: str) -> int:
        """Record one error of ``error_type`` for ``plugin`` and return its count."""
        validated_plugin = _validate_text(plugin, "plugin")
        validated_error_type = _validate_text(error_type, "error_type")
        with self._lock:
            state = self._state_locked(validated_plugin)
            count = state.errors.get(validated_error_type, 0) + 1
            state.errors[validated_error_type] = count
            return count

    def snapshot(self) -> dict[str, Any]:
        """Return an isolated, read-only snapshot of all plugin metrics.

        The returned mapping is keyed by plugin name. Each plugin entry has
        ``counters``, ``errors``, and ``durations`` mappings. Duration entries
        contain ``count``, ``total``, ``avg``, and ``max`` values in
        milliseconds.
        """
        with self._lock:
            plugins: dict[str, Any] = {}
            for plugin in sorted(self._plugins):
                state = self._plugins[plugin]
                counters = _FrozenDict(
                    (metric, state.counters[metric]) for metric in sorted(state.counters)
                )
                errors = _FrozenDict(
                    (error_type, state.errors[error_type])
                    for error_type in sorted(state.errors)
                )
                durations = _FrozenDict(
                    (
                        operation, _FrozenDict({
                            "count": stats.count,
                            "total": stats.total,
                            "avg": stats.total / stats.count,
                            "max": stats.maximum,
                        }),
                    )
                    for operation, stats in sorted(state.durations.items())
                )
                plugins[plugin] = _FrozenDict(
                    {"counters": counters, "errors": errors, "durations": durations}
                )
            return _FrozenDict(plugins)

    def _state_locked(self, plugin: str) -> _PluginMetricState:
        state = self._plugins.get(plugin)
        if state is None:
            state = _PluginMetricState()
            self._plugins[plugin] = state
        return state


class PluginEvent(_FrozenDict):
    """Immutable log event exposing keys as both mapping entries and attributes."""
    __slots__ = ()

    def __init__(
        self,
        *,
        timestamp: EventTimestamp,
        plugin: str,
        level: str,
        message: str,
        fields: Mapping[str, Any],
    ) -> None:
        """Create an immutable event whose field values are recursively redacted."""
        sanitized = _freeze_redacted(fields)
        dict.__init__(
            self,
            timestamp=timestamp,
            plugin=plugin,
            level=level,
            message=message,
            fields=sanitized,
        )

    def __getattr__(self, name: str) -> Any:
        """Expose mapping entries as attributes when no property exists."""
        try:
            return self[name]
        except KeyError as error:
            raise AttributeError(name) from error


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class PluginEventLog:
    """Thread-safe bounded ring buffer for structured plugin events.

    The buffer retains the newest ``max_events`` records, discards the oldest
    record when full, and increments :attr:`dropped` for each discarded event.
    Sensitive field keys are masked recursively before storage.
    """

    __slots__ = ("_clock", "_dropped", "_events", "_lock", "_max_events")

    def __init__(
        self,
        max_events: int = 1000,
        clock: EventClock | None = None,
        *,
        capacity: int | None = None,
        maxlen: int | None = None,
        max_entries: int | None = None,
    ) -> None:
        """Create an event log.

        Args:
            max_events: Maximum number of retained records.
            clock: Zero-argument callable returning an event timestamp, or an
                object with a callable ``now()`` method. Defaults to the
                current UTC datetime.
            capacity: Optional alias for ``max_events``.
            maxlen: Optional alias for ``max_events``.
            max_entries: Optional alias for ``max_events``.
        """
        aliases = [value for value in (capacity, maxlen, max_entries) if value is not None]
        if len(aliases) > 1:
            raise ValueError("Specify only one capacity alias")
        if aliases:
            max_events = aliases[0]
        self._max_events = _validate_capacity(max_events)
        if clock is None:
            self._clock: EventClock = _utc_now
        elif callable(clock):
            self._clock = clock
        else:
            now_method = getattr(clock, "now", None)
            if not callable(now_method):
                raise TypeError("clock must be callable or expose a callable now() method")
            self._clock = now_method
        self._lock = RLock()
        self._events: deque[PluginEvent] = deque(maxlen=self._max_events)
        self._dropped = 0

    @property
    def capacity(self) -> int:
        """Return the configured maximum number of retained events."""
        return self._max_events

    @property
    def max_events(self) -> int:
        """Return the configured maximum number of retained events."""
        return self._max_events

    @property
    def maxlen(self) -> int:
        """Return the configured maximum number of retained events."""
        return self._max_events

    @property
    def dropped(self) -> int:
        """Return the number of oldest events discarded after filling the buffer."""
        with self._lock:
            return self._dropped

    @property
    def dropped_count(self) -> int:
        """Alias for :attr:`dropped`."""
        return self.dropped

    def __len__(self) -> int:
        """Return the number of currently retained events."""
        with self._lock:
            return len(self._events)

    def append(
        self,
        plugin: str,
        level: str,
        message: str,
        fields: Mapping[str, Any] | None = None,
    ) -> PluginEvent:
        """Append one structured event and return its immutable record."""
        validated_plugin = _validate_text(plugin, "plugin")
        validated_level = _validate_text(level, "level")
        if not isinstance(message, str):
            raise TypeError("message must be a string")
        if fields is None:
            resolved_fields: Mapping[str, Any] = {}
        elif isinstance(fields, Mapping):
            resolved_fields = fields
        else:
            raise TypeError("fields must be a mapping or None")
        with self._lock:
            event = PluginEvent(
                timestamp=self._clock(),
                plugin=validated_plugin,
                level=validated_level,
                message=message,
                fields=resolved_fields,
            )
            if len(self._events) >= self._max_events:
                self._dropped += 1
            self._events.append(event)
            return event

    def query(
        self,
        plugin: str | None = None,
        level: str | None = None,
    ) -> list[PluginEvent]:
        """Return retained events filtered by plugin and level in append order.

        Level comparison is case-insensitive. Passing ``None`` for a filter
        leaves that dimension unfiltered.
        """
        validated_plugin = None if plugin is None else _validate_text(plugin, "plugin")
        validated_level = None if level is None else _validate_text(level, "level")
        normalized_level = None if validated_level is None else validated_level.casefold()
        with self._lock:
            return [
                event
                for event in self._events
                if (validated_plugin is None or event.plugin == validated_plugin)
                and (
                    normalized_level is None or event.level.casefold() == normalized_level
                )
            ]

    def filter(
        self,
        plugin: str | None = None,
        level: str | None = None,
    ) -> list[PluginEvent]:
        """Alias for :meth:`query`."""
        return self.query(plugin=plugin, level=level)

    def get_events(
        self,
        plugin: str | None = None,
        level: str | None = None,
    ) -> list[PluginEvent]:
        """Alias for :meth:`query`."""
        return self.query(plugin=plugin, level=level)


def _normalize_metric_fragment(name: object) -> str:
    normalized = _INVALID_METRIC_CHARACTERS.sub("_", str(name).strip().lower())
    normalized = _REPEATED_UNDERSCORES.sub("_", normalized).strip("_")
    return normalized or "metric"


def _counter_family_name(metric_name: object) -> str:
    base = f"{_PROMETHEUS_NAMESPACE}_{_normalize_metric_fragment(metric_name)}"
    return base if base.endswith("_total") else f"{base}_total"


def _escape_label_value(value: object) -> str:
    return str(value).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _escape_help_text(value: object) -> str:
    return str(value).replace("\\", "\\\\").replace("\n", "\\n")


def _render_labels(pairs: Iterable[tuple[str, object]]) -> str:
    rendered = [f'{name}="{_escape_label_value(value)}"' for name, value in pairs]
    return "{" + ",".join(rendered) + "}" if rendered else ""


def _format_metric_value(value: object) -> str:
    if isinstance(value, bool) or not isinstance(value, MetricNumber):
        raise TypeError("metric values must be numbers")
    if isinstance(value, int):
        return str(value)
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "+Inf" if value > 0 else "-Inf"
    return repr(float(value))


def _mapping_or_empty(value: object, field_name: str) -> Mapping[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise TypeError(f"snapshot {field_name} must be a mapping")
    return value


def _append_header(
    lines: list[str],
    name: str,
    help_text: str,
    metric_type: str,
) -> None:
    lines.append(f"# HELP {name} {_escape_help_text(help_text)}")
    lines.append(f"# TYPE {name} {metric_type}")


def export_prometheus(metrics: Mapping[str, Any]) -> str:
    """Render a :class:`PluginMetrics` snapshot in Prometheus text format.

    Counter names are normalized to ``flowforge_plugin_<metric>_total``.
    Errors are exported as ``flowforge_plugin_errors_total`` with ``plugin``
    and ``error_type`` labels. Durations are exported as a milliseconds
    summary plus average and maximum gauge families. All label values are
    escaped, and every populated family includes ``HELP`` and ``TYPE`` lines.
    """

    if not isinstance(metrics, Mapping):
        raise TypeError("metrics must be a mapping")

    counter_values: dict[str, dict[str, MetricNumber]] = {}
    counter_sources: dict[str, set[str]] = {}
    error_values: dict[tuple[str, str], MetricNumber] = {}
    durations: list[tuple[str, str, Mapping[str, Any]]] = []

    for raw_plugin, plugin_snapshot in sorted(metrics.items(), key=lambda item: str(item[0])):
        plugin = str(raw_plugin)
        if not isinstance(plugin_snapshot, Mapping):
            raise TypeError("each plugin snapshot must be a mapping")
        counters = _mapping_or_empty(plugin_snapshot.get("counters"), "counters")
        for raw_metric, amount in counters.items():
            metric_name = _counter_family_name(raw_metric)
            series = counter_values.setdefault(metric_name, {})
            if _format_metric_value(amount) in {"NaN", "+Inf", "-Inf"}:
                series[plugin] = amount
            else:
                series[plugin] = series.get(plugin, 0) + amount
            counter_sources.setdefault(metric_name, set()).add(str(raw_metric))

        errors = _mapping_or_empty(plugin_snapshot.get("errors"), "errors")
        for raw_error_type, count in errors.items():
            error_values[(plugin, str(raw_error_type))] = count

        duration_mapping = _mapping_or_empty(plugin_snapshot.get("durations"), "durations")
        for raw_operation, stats in duration_mapping.items():
            if not isinstance(stats, Mapping):
                raise TypeError("duration statistics must be mappings")
            durations.append((plugin, str(raw_operation), stats))

    lines: list[str] = []
    for metric_name in sorted(counter_values):
        source_names = ", ".join(sorted(counter_sources[metric_name]))
        _append_header(lines, metric_name, f"Plugin counter for {source_names}.", "counter")
        for plugin, value in sorted(counter_values[metric_name].items()):
            labels = _render_labels((("plugin", plugin),))
            lines.append(f"{metric_name}{labels} {_format_metric_value(value)}")

    if error_values:
        error_name = f"{_PROMETHEUS_NAMESPACE}_errors_total"
        _append_header(lines, error_name, "Plugin error counts by error type.", "counter")
        for (plugin, error_type), count in sorted(error_values.items()):
            labels = _render_labels((("plugin", plugin), ("error_type", error_type)))
            lines.append(f"{error_name}{labels} {_format_metric_value(count)}")

    if durations:
        ordered_durations = sorted(durations, key=lambda item: (item[0], item[1]))
        duration_name = f"{_PROMETHEUS_NAMESPACE}_duration_ms"
        _append_header(
            lines,
            duration_name,
            "Plugin operation duration statistics in milliseconds.",
            "summary",
        )
        for plugin, operation, stats in ordered_durations:
            labels = _render_labels((("plugin", plugin), ("operation", operation)))
            total = _format_metric_value(stats.get("total", 0.0))
            count = _format_metric_value(stats.get("count", 0))
            lines.append(f"{duration_name}_sum{labels} {total}")
            lines.append(f"{duration_name}_count{labels} {count}")

        gauge_families = (
            ("_avg", "avg", "Average plugin operation duration in milliseconds."),
            ("_max", "max", "Maximum plugin operation duration in milliseconds."),
        )
        for suffix, stat_key, help_text in gauge_families:
            gauge_name = f"{duration_name}{suffix}"
            _append_header(lines, gauge_name, help_text, "gauge")
            for plugin, operation, stats in ordered_durations:
                labels = _render_labels((("plugin", plugin), ("operation", operation)))
                value = _format_metric_value(stats.get(stat_key, 0.0))
                lines.append(f"{gauge_name}{labels} {value}")

    return "\n".join(lines) + ("\n" if lines else "")


__all__ = [
    "PluginEvent",
    "PluginEventLog",
    "PluginMetrics",
    "export_prometheus",
]
