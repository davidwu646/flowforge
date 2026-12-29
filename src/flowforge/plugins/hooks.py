"""Thread-safe plugin extension-point hook bus with isolated handler failures."""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from .errors import PluginError


HookHandler = Callable[[Mapping[str, Any]], Any]
"""Callable invoked by :class:`PluginHookBus` for a hook emission."""


class PluginHookNotDeclaredError(PluginError, ValueError):
    """Raised in strict mode when a hook has not been declared first."""

    code = "PLUGIN_HOOK_NOT_DECLARED"

    def __init__(self, hook_name: str, *, operation: str) -> None:
        """Initialize the error for an attempted hook operation.

        Args:
            hook_name: Name of the undeclared hook.
            operation: Bus operation that rejected the hook, such as
                ``"register"`` or ``"emit"``.
        """

        self.hook_name = hook_name
        self.operation = operation
        super().__init__(
            (
                f"Hook {hook_name!r} is not declared "
                f"(strict mode, operation={operation!r})"
            ),
            details={"hook_name": hook_name, "operation": operation},
        )


class HookOutcome(StrEnum):
    """Normalized outcome of one hook handler invocation."""

    SUCCESS = "success"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class HookSubscription:
    """Opaque handle identifying one registered hook handler.

    Attributes:
        hook_name: Name of the subscribed hook.
        plugin_name: Name of the plugin that registered the handler.
        priority: Ordering priority; higher values run first.
        once: Whether the subscription is removed after its first invocation.
        registration_order: Monotonic sequence number used to preserve
            registration order among handlers with equal priority.
    """

    hook_name: str
    plugin_name: str
    priority: int
    once: bool
    registration_order: int


@dataclass(frozen=True, slots=True)
class HookResult:
    """Structured result of invoking one hook handler.

    Attributes:
        hook_name: Name of the emitted hook.
        plugin_name: Name of the plugin owning the handler.
        priority: Priority of the invoked subscription.
        once: Whether the invoked subscription was one-shot.
        outcome: Whether the handler completed successfully or raised.
        value: Handler return value when ``outcome`` is successfully completed.
        error_type: Exception class name when the handler raised an error.
        error_message: Exception message when the handler raised an error.
    """

    hook_name: str
    plugin_name: str
    priority: int
    once: bool
    outcome: HookOutcome
    value: Any = None
    error_type: str | None = None
    error_message: str | None = None

    @property
    def ok(self) -> bool:
        """Return whether the handler completed without raising."""

        return self.outcome is HookOutcome.SUCCESS

    @property
    def error(self) -> str | None:
        """Return the recorded error message, if any."""

        return self.error_message


@dataclass(frozen=True, slots=True)
class _HookRegistration:
    """Internal pairing of a public subscription handle and its callable."""

    subscription: HookSubscription
    handler: HookHandler


def _validate_identifier(value: object, *, label: str) -> str:
    """Validate a hook or plugin identifier."""

    if not isinstance(value, str):
        raise TypeError(f"{label} must be a string")
    if not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    return value


def _freeze_value(value: Any) -> Any:
    """Recursively convert common mutable containers to immutable equivalents."""

    if isinstance(value, Mapping):
        return MappingProxyType(
            {key: _freeze_value(item) for key, item in value.items()}
        )
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_value(item) for item in value)
    if isinstance(value, (set, frozenset)):
        return frozenset(_freeze_value(item) for item in value)
    return value


def _freeze_payload(payload: Mapping[str, Any] | None) -> Mapping[str, Any]:
    """Return an immutable mapping view isolated from all later mutations."""

    if payload is None:
        return MappingProxyType({})
    if not isinstance(payload, Mapping):
        raise TypeError("payload must be a mapping or None")
    return MappingProxyType(
        {key: _freeze_value(value) for key, value in payload.items()}
    )


class PluginHookBus:
    """Synchronous, thread-safe hook bus for plugin extension points.

    Handlers are invoked from a sorted snapshot in descending priority order,
    preserving registration order for equal priorities. The bus lock is never
    held while user code runs, so handlers may safely register, unregister, or
    emit hooks re-entrantly.

    In strict mode, hooks must be declared with :meth:`declare_hook` before
    they can be registered or emitted. Non-strict mode permits undeclared hook
    names and records active names for introspection.
    """

    def __init__(self, strict: bool = False) -> None:
        """Initialize an empty hook bus.

        Args:
            strict: Require hooks to be declared before registration or
                emission when true. Defaults to false.

        Raises:
            TypeError: If ``strict`` is not a bool.
        """

        if not isinstance(strict, bool):
            raise TypeError("strict must be a bool")
        self._strict = strict
        self._lock = threading.RLock()
        self._declared_hooks: dict[str, str] = {}
        self._handlers: dict[str, list[_HookRegistration]] = {}
        self._next_order = 0

    @property
    def strict(self) -> bool:
        """Return whether strict hook declaration checking is enabled."""

        return self._strict

    def declare_hook(self, name: str, description: str = "") -> None:
        """Declare a known hook name and optional description.

        Declaring an existing hook updates its description while preserving its
        original position in :meth:`list_hooks`. Declaration is idempotent.

        Args:
            name: Non-empty hook name.
            description: Human-readable description of the hook.

        Raises:
            TypeError: If ``name`` or ``description`` is not a string.
            ValueError: If ``name`` is empty or whitespace-only.
        """

        hook_name = _validate_identifier(name, label="hook name")
        if not isinstance(description, str):
            raise TypeError("hook description must be a string")
        with self._lock:
            self._declared_hooks[hook_name] = description

    def register(
        self,
        hook_name: str,
        handler: HookHandler,
        plugin_name: str,
        priority: int = 0,
        once: bool = False,
    ) -> HookSubscription:
        """Register a handler for a hook.

        Args:
            hook_name: Hook to subscribe to.
            handler: Callable receiving an immutable payload mapping. It may
                return any value and raise exceptions without affecting other
                handlers.
            plugin_name: Name of the plugin owning ``handler``.
            priority: Scheduling priority; higher values run first.
            once: Remove the subscription after its first invocation, even if
                the handler raises.

        Returns:
            A subscription handle suitable for :meth:`unregister`.

        Raises:
            PluginHookNotDeclaredError: In strict mode when ``hook_name`` has
                not been declared.
            TypeError: If an argument has an invalid type.
            ValueError: If a name is empty or whitespace-only.
        """

        hook = _validate_identifier(hook_name, label="hook name")
        plugin = _validate_identifier(plugin_name, label="plugin name")
        if not callable(handler):
            raise TypeError("handler must be callable")
        if not isinstance(priority, int) or isinstance(priority, bool):
            raise TypeError("priority must be an int")
        if not isinstance(once, bool):
            raise TypeError("once must be a bool")

        with self._lock:
            if self._strict and hook not in self._declared_hooks:
                raise PluginHookNotDeclaredError(hook, operation="register")
            order = self._next_order
            self._next_order += 1
            subscription = HookSubscription(
                hook_name=hook,
                plugin_name=plugin,
                priority=priority,
                once=once,
                registration_order=order,
            )
            self._handlers.setdefault(hook, []).append(
                _HookRegistration(subscription=subscription, handler=handler)
            )
            return subscription

    def unregister(
        self,
        handle_or_plugin: HookSubscription | str | None = None,
        hook_name: str | None = None,
        *,
        plugin_name: str | None = None,
    ) -> int:
        """Remove one or more hook subscriptions.

        Supported forms are ``unregister(handle)``,
        ``unregister(plugin_name, hook_name)``, and the equivalent
        ``unregister(plugin_name=..., hook_name=...)`` keyword form. For a
        plugin/hook pair, every subscription matching both names is removed.

        Args:
            handle_or_plugin: A subscription handle, or the plugin name when
                removing by plugin and hook.
            hook_name: Hook name when removing by plugin and hook.
            plugin_name: Optional plugin-name keyword form.

        Returns:
            Number of subscriptions removed.

        Raises:
            TypeError: If the supplied argument combination is invalid.
            ValueError: If a provided name is empty or whitespace-only.
        """

        if isinstance(handle_or_plugin, HookSubscription):
            if hook_name is not None or plugin_name is not None:
                raise TypeError(
                    "a subscription handle cannot be combined with plugin or hook names"
                )
            return self._unregister_handle(handle_or_plugin)

        resolved_plugin: str
        resolved_hook: str | None
        if handle_or_plugin is None:
            if plugin_name is None:
                raise TypeError(
                    "unregister requires a subscription handle or plugin and hook names"
                )
            resolved_plugin = plugin_name
            resolved_hook = hook_name
        elif isinstance(handle_or_plugin, str):
            if plugin_name is None:
                resolved_plugin = handle_or_plugin
                resolved_hook = hook_name
            else:
                if hook_name is not None:
                    raise TypeError(
                        "provide hook_name either positionally or as a keyword, "
                        "not both"
                    )
                resolved_plugin = plugin_name
                resolved_hook = handle_or_plugin
        else:
            raise TypeError(
                "unregister expects a HookSubscription or a plugin name string"
            )

        if resolved_hook is None:
            raise TypeError("unregister by plugin requires a hook name")
        plugin = _validate_identifier(resolved_plugin, label="plugin name")
        hook = _validate_identifier(resolved_hook, label="hook name")
        with self._lock:
            registrations = self._handlers.get(hook)
            if not registrations:
                return 0
            remaining = [
                registration
                for registration in registrations
                if registration.subscription.plugin_name != plugin
            ]
            removed = len(registrations) - len(remaining)
            if remaining:
                self._handlers[hook] = remaining
            else:
                self._handlers.pop(hook, None)
            return removed

    def _unregister_handle(self, handle: HookSubscription) -> int:
        """Remove the exact subscription represented by a handle."""

        with self._lock:
            registrations = self._handlers.get(handle.hook_name)
            if not registrations:
                return 0
            for index, registration in enumerate(registrations):
                if (
                    registration.subscription.registration_order
                    == handle.registration_order
                ):
                    del registrations[index]
                    if not registrations:
                        self._handlers.pop(handle.hook_name, None)
                    return 1
            return 0

    def unregister_plugin(
        self,
        plugin: str | None = None,
        *,
        plugin_name: str | None = None,
    ) -> int:
        """Remove every hook subscription owned by a plugin.

        Args:
            plugin: Plugin name whose subscriptions should be removed.
            plugin_name: Keyword alias for ``plugin``.

        Returns:
            Number of subscriptions removed across all hooks.

        Raises:
            TypeError: If no plugin name is provided or both forms conflict.
            ValueError: If the plugin name is empty or whitespace-only.
        """

        if plugin is None and plugin_name is None:
            raise TypeError("unregister_plugin requires a plugin name")
        if plugin is not None and plugin_name is not None and plugin != plugin_name:
            raise ValueError("plugin and plugin_name must match when both are provided")
        resolved = _validate_identifier(
            plugin if plugin is not None else plugin_name,
            label="plugin name",
        )

        removed = 0
        with self._lock:
            for hook_name in list(self._handlers):
                registrations = self._handlers[hook_name]
                remaining = [
                    registration
                    for registration in registrations
                    if registration.subscription.plugin_name != resolved
                ]
                removed += len(registrations) - len(remaining)
                if remaining:
                    self._handlers[hook_name] = remaining
                else:
                    self._handlers.pop(hook_name, None)
        return removed

    def emit(
        self,
        hook_name: str,
        payload: Mapping[str, Any] | None = None,
    ) -> list[HookResult]:
        """Invoke all handlers for a hook and collect structured results.

        Handlers run in descending priority order and, for equal priorities, in
        registration order. Exceptions are isolated per handler and returned
        as :class:`HookResult` error entries instead of propagating.

        Args:
            hook_name: Hook to emit.
            payload: Optional mapping passed to every handler as an immutable
                mapping view. Nested mappings, lists, tuples, and sets are
                copied into immutable equivalents.

        Returns:
            One :class:`HookResult` per invoked handler, in invocation order.

        Raises:
            PluginHookNotDeclaredError: In strict mode when ``hook_name`` has
                not been declared.
            TypeError: If ``hook_name`` or ``payload`` has an invalid type.
            ValueError: If ``hook_name`` is empty or whitespace-only.
        """

        hook = _validate_identifier(hook_name, label="hook name")
        snapshot = self._snapshot(hook, operation="emit")
        frozen_payload = _freeze_payload(payload)
        results: list[HookResult] = []

        for registration in snapshot:
            subscription = registration.subscription
            if subscription.once and not self._claim_once(registration):
                continue
            try:
                value = registration.handler(frozen_payload)
            except Exception as exc:
                results.append(
                    HookResult(
                        hook_name=hook,
                        plugin_name=subscription.plugin_name,
                        priority=subscription.priority,
                        once=subscription.once,
                        outcome=HookOutcome.ERROR,
                        value=None,
                        error_type=type(exc).__name__,
                        error_message=str(exc),
                    )
                )
            else:
                results.append(
                    HookResult(
                        hook_name=hook,
                        plugin_name=subscription.plugin_name,
                        priority=subscription.priority,
                        once=subscription.once,
                        outcome=HookOutcome.SUCCESS,
                        value=value,
                    )
                )
        return results

    def emit_first(
        self,
        hook_name: str,
        payload: Mapping[str, Any] | None = None,
    ) -> Any:
        """Return the first non-``None`` handler result and stop emitting.

        Handlers run in the same order as :meth:`emit`. A raising handler does
        not stop subsequent handlers; it is simply skipped. Only handlers that
        were actually invoked have their ``once`` subscriptions consumed.

        Args:
            hook_name: Hook to emit.
            payload: Optional mapping passed as an immutable mapping view.

        Returns:
            The first non-``None`` handler result, or ``None`` if no handler
            returns a non-``None`` value.

        Raises:
            PluginHookNotDeclaredError: In strict mode when ``hook_name`` has
                not been declared.
            TypeError: If ``hook_name`` or ``payload`` has an invalid type.
            ValueError: If ``hook_name`` is empty or whitespace-only.
        """

        hook = _validate_identifier(hook_name, label="hook name")
        snapshot = self._snapshot(hook, operation="emit_first")
        frozen_payload = _freeze_payload(payload)

        for registration in snapshot:
            subscription = registration.subscription
            if subscription.once and not self._claim_once(registration):
                continue
            try:
                value = registration.handler(frozen_payload)
            except Exception:
                continue
            if value is not None:
                return value
        return None

    def _snapshot(
        self,
        hook_name: str,
        *,
        operation: str,
    ) -> list[_HookRegistration]:
        """Take a lock-protected, invocation-ordered snapshot of handlers."""

        with self._lock:
            if self._strict and hook_name not in self._declared_hooks:
                raise PluginHookNotDeclaredError(hook_name, operation=operation)
            registrations = list(self._handlers.get(hook_name, ()))
        registrations.sort(
            key=lambda registration: (
                -registration.subscription.priority,
                registration.subscription.registration_order,
            )
        )
        return registrations

    def _claim_once(self, registration: _HookRegistration) -> bool:
        """Atomically remove and claim a once subscription for invocation."""

        subscription = registration.subscription
        with self._lock:
            registrations = self._handlers.get(subscription.hook_name)
            if not registrations:
                return False
            for index, candidate in enumerate(registrations):
                if (
                    candidate.subscription.registration_order
                    == subscription.registration_order
                ):
                    del registrations[index]
                    if not registrations:
                        self._handlers.pop(subscription.hook_name, None)
                    return True
            return False

    def list_hooks(self) -> list[str]:
        """Return declared hook names plus active undeclared hook names.

        Returns:
            Hook names in declaration order, followed by active hooks that were
            used in non-strict mode without being declared.
        """

        with self._lock:
            hooks = list(self._declared_hooks)
            hooks.extend(
                hook_name
                for hook_name, registrations in self._handlers.items()
                if registrations and hook_name not in self._declared_hooks
            )
            return hooks

    def handler_count(self, hook_name: str | None = None) -> int:
        """Return the number of registered handlers.

        Args:
            hook_name: Optional hook to inspect. When omitted, the total count
                across all hooks is returned.

        Returns:
            Number of currently registered handlers.

        Raises:
            TypeError: If ``hook_name`` is neither ``None`` nor a string.
            ValueError: If ``hook_name`` is empty or whitespace-only.
        """

        with self._lock:
            if hook_name is None:
                return sum(
                    len(registrations) for registrations in self._handlers.values()
                )
            hook = _validate_identifier(hook_name, label="hook name")
            return len(self._handlers.get(hook, ()))


__all__ = [
    "HookHandler",
    "HookOutcome",
    "HookResult",
    "HookSubscription",
    "PluginHookBus",
    "PluginHookNotDeclaredError",
]
