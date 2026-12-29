"""Thread-safe plugin lifecycle state management and transition history."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from threading import RLock
from types import MappingProxyType
from typing import Any

from .errors import (
    PluginConflictError,
    PluginError,
    PluginManifestError,
    PluginNotFoundError,
)
from .manifest import PluginManifest


class PluginState(StrEnum):
    """Lifecycle states supported for a managed plugin."""

    DISCOVERED = "discovered"
    VALIDATED = "validated"
    ENABLED = "enabled"
    DISABLED = "disabled"
    FAILED = "failed"


PluginLifecycleState = PluginState

VALID_TRANSITIONS: Mapping[PluginState, frozenset[PluginState]] = MappingProxyType(
    {
        PluginState.DISCOVERED: frozenset(
            {PluginState.VALIDATED, PluginState.FAILED}
        ),
        PluginState.VALIDATED: frozenset(
            {PluginState.ENABLED, PluginState.FAILED}
        ),
        PluginState.ENABLED: frozenset(
            {PluginState.DISABLED, PluginState.FAILED}
        ),
        PluginState.DISABLED: frozenset(
            {PluginState.ENABLED, PluginState.FAILED}
        ),
        PluginState.FAILED: frozenset({PluginState.DISCOVERED}),
    }
)

PluginValidator = Callable[[PluginManifest], Any]
LifecycleHook = Callable[[PluginManifest], Any]
LifecycleClock = Callable[[], datetime]


class PluginLifecycleError(PluginError):
    """Base class for plugin lifecycle management failures."""

    code = "PLUGIN_LIFECYCLE_ERROR"


class PluginTransitionError(PluginLifecycleError):
    """Raised when a lifecycle state transition is not allowed."""

    code = "PLUGIN_TRANSITION_ERROR"

    def __init__(
        self,
        plugin_name: str,
        from_state: PluginState,
        to_state: PluginState,
        *,
        message: str | None = None,
    ) -> None:
        self.plugin_name = plugin_name
        self.from_state = from_state
        self.current_state = from_state
        self.to_state = to_state
        self.target_state = to_state
        if message is None:
            message = (
                f"Plugin {plugin_name!r} cannot transition from state "
                f"{from_state.value!r} to state {to_state.value!r}"
            )
        super().__init__(
            message,
            details={
                "plugin": plugin_name,
                "plugin_name": plugin_name,
                "from_state": from_state.value,
                "current_state": from_state.value,
                "to_state": to_state.value,
                "target_state": to_state.value,
            },
        )


class PluginValidationError(PluginLifecycleError):
    """Raised when an injected plugin validator rejects a manifest."""

    code = "PLUGIN_VALIDATION_ERROR"

    def __init__(
        self,
        plugin_name: str,
        reason: str,
        *,
        error_type: str | None = None,
    ) -> None:
        self.plugin_name = plugin_name
        self.reason = reason
        self.error_type = error_type
        details: dict[str, Any] = {
            "plugin": plugin_name,
            "plugin_name": plugin_name,
            "reason": reason,
        }
        if error_type is not None:
            details["error_type"] = error_type
        super().__init__(
            f"Plugin {plugin_name!r} failed validation: {reason}",
            details=details,
        )


class PluginHookError(PluginLifecycleError):
    """Raised when an enable or disable hook fails and is rolled back."""

    code = "PLUGIN_HOOK_ERROR"

    def __init__(
        self,
        plugin_name: str,
        hook_name: str,
        from_state: PluginState,
        to_state: PluginState,
        reason: str,
        *,
        error_type: str | None = None,
    ) -> None:
        self.plugin_name = plugin_name
        self.hook_name = hook_name
        self.hook = hook_name
        self.from_state = from_state
        self.current_state = from_state
        self.to_state = to_state
        self.target_state = to_state
        self.reason = reason
        self.error_type = error_type
        details: dict[str, Any] = {
            "plugin": plugin_name,
            "plugin_name": plugin_name,
            "hook": hook_name,
            "from_state": from_state.value,
            "current_state": from_state.value,
            "to_state": to_state.value,
            "target_state": to_state.value,
            "reason": reason,
        }
        if error_type is not None:
            details["error_type"] = error_type
        super().__init__(
            (
                f"Plugin {plugin_name!r} {hook_name} hook failed while transitioning "
                f"from {from_state.value!r} to {to_state.value!r}: {reason}"
            ),
            details=details,
        )


@dataclass(frozen=True, slots=True)
class PluginLifecycleEvent:
    """Immutable record of a lifecycle transition or failed transition attempt."""

    plugin_name: str
    from_state: PluginState
    to_state: PluginState
    timestamp: datetime
    reason: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.from_state, PluginState):
            object.__setattr__(
                self,
                "from_state",
                PluginState(self.from_state),
            )
        if not isinstance(self.to_state, PluginState):
            object.__setattr__(self, "to_state", PluginState(self.to_state))

    @property
    def plugin(self) -> str:
        """Return the name of the plugin associated with this event."""

        return self.plugin_name

    @property
    def previous_state(self) -> PluginState:
        """Return the source state of the transition attempt."""

        return self.from_state

    @property
    def new_state(self) -> PluginState:
        """Return the target state of the transition attempt."""

        return self.to_state


class PluginLifecycleSummary(dict[str, Any]):
    """Snapshot of lifecycle state counts and plugin names grouped by state."""

    __slots__ = ()

    def __init__(
        self,
        counts: Mapping[PluginState, int],
        plugins: Mapping[PluginState, Sequence[str]],
    ) -> None:
        counts_snapshot = {
            state: int(counts.get(state, 0)) for state in PluginState
        }
        plugins_snapshot = {
            state: list(plugins.get(state, ())) for state in PluginState
        }
        super().__init__(counts=counts_snapshot, plugins=plugins_snapshot)

    @property
    def counts(self) -> dict[PluginState, int]:
        """Return the number of plugins in each lifecycle state."""

        return super().__getitem__("counts")

    @property
    def plugins(self) -> dict[PluginState, list[str]]:
        """Return sorted plugin names grouped by lifecycle state."""

        return super().__getitem__("plugins")

    @property
    def by_state(self) -> dict[PluginState, list[str]]:
        """Alias for :attr:`plugins`."""

        return self.plugins

    @property
    def by_status(self) -> dict[PluginState, list[str]]:
        """Alias for :attr:`plugins`."""

        return self.by_state

    @property
    def total(self) -> int:
        """Return the total number of managed plugins."""

        return sum(self.counts.values())

    def __getitem__(self, key: str) -> Any:
        if key in ("counts", "plugins"):
            return super().__getitem__(key)
        try:
            state = PluginState(key)
        except ValueError:
            return super().__getitem__(key)
        return self.plugins[state]

    def get(self, key: str, default: Any = None) -> Any:
        """Return a summary section or state plugin list with a default."""

        try:
            return self[key]
        except KeyError:
            return default


@dataclass(slots=True)
class _PluginEntry:
    manifest: PluginManifest
    state: PluginState = PluginState.DISCOVERED
    pending_target: PluginState | None = None
    failure_reason: str | None = None


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _exception_reason(exc: Exception) -> str:
    message = str(exc).strip()
    return message if message else type(exc).__name__


class PluginLifecycleManager:
    """Manage plugin manifests, lifecycle states, and immutable event history.

    The ``validator``, ``on_enable``, and ``on_disable`` callbacks receive the
    plugin's :class:`PluginManifest` and run outside the internal lock. Before
    a callback executes, the manager validates the intended transition and
    reserves it; concurrent transitions for the same plugin fail clearly
    instead of racing.
    """

    def __init__(
        self,
        validator: PluginValidator | None = None,
        on_enable: LifecycleHook | None = None,
        on_disable: LifecycleHook | None = None,
        clock: LifecycleClock | None = None,
    ) -> None:
        """Create an empty manager with optional callbacks and clock."""

        self._lock = RLock()
        self._entries: dict[str, _PluginEntry] = {}
        self._events: dict[str, list[PluginLifecycleEvent]] = {}
        self._validator = validator
        self._on_enable = on_enable
        self._on_disable = on_disable
        self._clock: LifecycleClock = clock if clock is not None else _utc_now

    def register(self, manifest: PluginManifest) -> PluginManifest:
        """Register a manifest in the ``discovered`` state.

        Raises:
            PluginManifestError: If ``manifest`` is not a ``PluginManifest``.
            PluginConflictError: If the plugin name is already registered.
        """

        if not isinstance(manifest, PluginManifest):
            raise PluginManifestError(
                "PluginLifecycleManager.register expects a PluginManifest",
                field="manifest",
                reason="invalid_type",
                details={"value_type": type(manifest).__name__},
            )
        with self._lock:
            if manifest.name in self._entries:
                raise PluginConflictError(manifest.name)
            self._entries[manifest.name] = _PluginEntry(manifest=manifest)
            self._events[manifest.name] = []
        return manifest

    def validate(
        self,
        name: str,
        validator: PluginValidator | None = None,
        reason: str | None = None,
    ) -> PluginState:
        """Validate a discovered plugin and move it to ``validated``.

        The optional per-call ``validator`` overrides the manager-level
        validator. A validator signals failure by raising an exception or by
        returning ``False``. On failure the plugin enters ``failed`` and the
        failure reason is recorded in the event history.

        Raises:
            PluginNotFoundError: If ``name`` is not registered.
            PluginTransitionError: If the current state cannot be validated.
            PluginValidationError: If the validator rejects the manifest.
        """

        callback = validator if validator is not None else self._validator
        with self._lock:
            entry = self._require_entry_locked(name)
            previous_state = self._reserve_transition_locked(
                name,
                entry,
                PluginState.VALIDATED,
            )
            manifest = entry.manifest

        try:
            if callback is not None:
                result = callback(manifest)
                if result is False:
                    raise ValueError("validator returned False")
        except Exception as exc:
            failure_reason = _exception_reason(exc)
            with self._lock:
                entry.pending_target = None
                entry.state = PluginState.FAILED
                entry.failure_reason = failure_reason
                self._record_event_locked(
                    name,
                    previous_state,
                    PluginState.FAILED,
                    failure_reason,
                )
            raise PluginValidationError(
                name,
                failure_reason,
                error_type=type(exc).__name__,
            ) from exc

        with self._lock:
            entry.pending_target = None
            entry.state = PluginState.VALIDATED
            entry.failure_reason = None
            self._record_event_locked(
                name,
                previous_state,
                PluginState.VALIDATED,
                reason if reason is not None else "validation passed",
            )
        return PluginState.VALIDATED

    def enable(
        self,
        name: str,
        reason: str | None = None,
    ) -> PluginState:
        """Enable a validated or disabled plugin, invoking ``on_enable``.

        If the hook raises, the plugin is rolled back to its previous state,
        a failed transition event is recorded, and ``PluginHookError`` is
        raised with the original exception as its cause.

        Raises:
            PluginNotFoundError: If ``name`` is not registered.
            PluginTransitionError: If the current state cannot be enabled.
            PluginHookError: If the ``on_enable`` hook fails.
        """

        with self._lock:
            entry = self._require_entry_locked(name)
            previous_state = self._reserve_transition_locked(
                name,
                entry,
                PluginState.ENABLED,
            )
            manifest = entry.manifest

        try:
            if self._on_enable is not None:
                self._on_enable(manifest)
        except Exception as exc:
            failure_reason = _exception_reason(exc)
            with self._lock:
                entry.pending_target = None
                entry.state = previous_state
                self._record_event_locked(
                    name,
                    previous_state,
                    PluginState.ENABLED,
                    f"on_enable hook failed: {failure_reason}",
                )
            raise PluginHookError(
                name,
                "on_enable",
                previous_state,
                PluginState.ENABLED,
                failure_reason,
                error_type=type(exc).__name__,
            ) from exc

        with self._lock:
            entry.pending_target = None
            entry.state = PluginState.ENABLED
            entry.failure_reason = None
            self._record_event_locked(
                name,
                previous_state,
                PluginState.ENABLED,
                reason if reason is not None else "enabled",
            )
        return PluginState.ENABLED

    def disable(
        self,
        name: str,
        reason: str | None = None,
    ) -> PluginState:
        """Disable an enabled plugin, invoking ``on_disable``.

        If the hook raises, the plugin is rolled back to ``enabled``, a failed
        transition event is recorded, and ``PluginHookError`` is raised with
        the original exception as its cause.

        Raises:
            PluginNotFoundError: If ``name`` is not registered.
            PluginTransitionError: If the current state cannot be disabled.
            PluginHookError: If the ``on_disable`` hook fails.
        """

        with self._lock:
            entry = self._require_entry_locked(name)
            previous_state = self._reserve_transition_locked(
                name,
                entry,
                PluginState.DISABLED,
            )
            manifest = entry.manifest

        try:
            if self._on_disable is not None:
                self._on_disable(manifest)
        except Exception as exc:
            failure_reason = _exception_reason(exc)
            with self._lock:
                entry.pending_target = None
                entry.state = previous_state
                self._record_event_locked(
                    name,
                    previous_state,
                    PluginState.DISABLED,
                    f"on_disable hook failed: {failure_reason}",
                )
            raise PluginHookError(
                name,
                "on_disable",
                previous_state,
                PluginState.DISABLED,
                failure_reason,
                error_type=type(exc).__name__,
            ) from exc

        with self._lock:
            entry.pending_target = None
            entry.state = PluginState.DISABLED
            entry.failure_reason = None
            self._record_event_locked(
                name,
                previous_state,
                PluginState.DISABLED,
                reason if reason is not None else "disabled",
            )
        return PluginState.DISABLED

    def mark_failed(
        self,
        name: str,
        reason: str = "marked failed",
    ) -> PluginState:
        """Move a non-failed plugin into the ``failed`` state.

        Raises:
            PluginNotFoundError: If ``name`` is not registered.
            PluginTransitionError: If the plugin is already failed.
        """

        actual_reason = reason if reason is not None else "marked failed"
        with self._lock:
            entry = self._require_entry_locked(name)
            previous_state = self._reserve_transition_locked(
                name,
                entry,
                PluginState.FAILED,
            )
            entry.pending_target = None
            entry.state = PluginState.FAILED
            entry.failure_reason = actual_reason
            self._record_event_locked(
                name,
                previous_state,
                PluginState.FAILED,
                actual_reason,
            )
        return PluginState.FAILED

    def reset(
        self,
        name: str,
        reason: str = "reset",
    ) -> PluginState:
        """Reset a failed plugin to ``discovered`` so validation can be retried.

        Raises:
            PluginNotFoundError: If ``name`` is not registered.
            PluginTransitionError: If the plugin is not in the ``failed`` state.
        """

        actual_reason = reason if reason is not None else "reset"
        with self._lock:
            entry = self._require_entry_locked(name)
            previous_state = self._reserve_transition_locked(
                name,
                entry,
                PluginState.DISCOVERED,
            )
            entry.pending_target = None
            entry.state = PluginState.DISCOVERED
            entry.failure_reason = None
            self._record_event_locked(
                name,
                previous_state,
                PluginState.DISCOVERED,
                actual_reason,
            )
        return PluginState.DISCOVERED

    def state(self, name: str) -> PluginState:
        """Return the current lifecycle state of a registered plugin."""

        with self._lock:
            return self._require_entry_locked(name).state

    def get_state(self, name: str) -> PluginState:
        """Alias for :meth:`state`."""

        return self.state(name)

    def get(self, name: str) -> PluginManifest:
        """Return the manifest for a registered plugin."""

        with self._lock:
            return self._require_entry_locked(name).manifest

    def manifest(self, name: str) -> PluginManifest:
        """Alias for :meth:`get`."""

        return self.get(name)

    def failure_reason(self, name: str) -> str | None:
        """Return the recorded failure reason for a plugin, if any."""

        with self._lock:
            return self._require_entry_locked(name).failure_reason

    def list(self) -> list[PluginManifest]:
        """Return all managed manifests ordered by plugin name."""

        with self._lock:
            return sorted(
                (entry.manifest for entry in self._entries.values()),
                key=lambda manifest: manifest.name,
            )

    def history(self, plugin: str) -> list[PluginLifecycleEvent]:
        """Return a snapshot of lifecycle events for ``plugin`` in order."""

        with self._lock:
            self._require_entry_locked(plugin)
            return list(self._events[plugin])

    def status(self) -> PluginLifecycleSummary:
        """Return state counts and sorted plugin names grouped by state."""

        with self._lock:
            counts = {state: 0 for state in PluginState}
            plugins: dict[PluginState, list[str]] = {
                state: [] for state in PluginState
            }
            for name in sorted(self._entries):
                current_state = self._entries[name].state
                counts[current_state] += 1
                plugins[current_state].append(name)
        return PluginLifecycleSummary(counts, plugins)

    def __contains__(self, name: object) -> bool:
        with self._lock:
            return isinstance(name, str) and name in self._entries

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def _require_entry_locked(self, name: object) -> _PluginEntry:
        if not isinstance(name, str):
            raise PluginNotFoundError(name)
        entry = self._entries.get(name)
        if entry is None:
            raise PluginNotFoundError(name)
        return entry

    def _reserve_transition_locked(
        self,
        name: str,
        entry: _PluginEntry,
        target_state: PluginState,
    ) -> PluginState:
        current_state = entry.state
        if entry.pending_target is not None:
            raise PluginTransitionError(
                name,
                current_state,
                target_state,
                message=(
                    f"Plugin {name!r} already has a pending transition from "
                    f"{current_state.value!r} to {entry.pending_target.value!r}; "
                    f"cannot start transition to {target_state.value!r}"
                ),
            )
        if target_state not in VALID_TRANSITIONS[current_state]:
            raise PluginTransitionError(name, current_state, target_state)
        entry.pending_target = target_state
        return current_state

    def _record_event_locked(
        self,
        name: str,
        from_state: PluginState,
        to_state: PluginState,
        reason: str,
    ) -> None:
        self._events[name].append(
            PluginLifecycleEvent(
                plugin_name=name,
                from_state=from_state,
                to_state=to_state,
                timestamp=self._clock(),
                reason=reason,
            )
        )


__all__ = [
    "LifecycleClock",
    "LifecycleHook",
    "PluginHookError",
    "PluginLifecycleError",
    "PluginLifecycleEvent",
    "PluginLifecycleManager",
    "PluginLifecycleState",
    "PluginLifecycleSummary",
    "PluginState",
    "PluginTransitionError",
    "PluginValidationError",
    "PluginValidator",
    "VALID_TRANSITIONS",
]
