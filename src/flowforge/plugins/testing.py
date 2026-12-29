"""Test doubles and assertion helpers for FlowForge plugin authors.

The helpers in this module make it possible to exercise a
:class:`~flowforge.plugins.adapter.PluginNodeSpec` without loading a plugin
registry or starting a workflow engine.  They are intentionally small and
deterministic so plugin test suites can focus on handler behaviour.
"""

from __future__ import annotations

import inspect
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, MutableMapping
from dataclasses import dataclass
from functools import wraps
from typing import Any, NamedTuple, ParamSpec, Protocol, TypeVar, cast

from .adapter import PluginNodeSpec
from .manifest import PluginManifest

P = ParamSpec("P")
R = TypeVar("R")


class LogEntry(dict[str, str]):
    """One captured log record with both mapping and attribute access.

    Entries store ``level`` and ``message``.  They compare equal to an
    equivalent mapping or to a ``(level, message)`` tuple, which keeps tests
    concise regardless of whether they inspect attributes, keys, or tuples.
    """

    __slots__ = ()

    def __init__(self, level: str, message: str) -> None:
        super().__init__(level=level, message=message)

    @property
    def level(self) -> str:
        """Return the log level."""

        return self["level"]

    @property
    def message(self) -> str:
        """Return the log message."""

        return self["message"]

    def __eq__(self, other: object) -> bool:
        if isinstance(other, tuple) and len(other) == 2:
            return (self.level, self.message) == other
        return super().__eq__(other)

    def __ne__(self, other: object) -> bool:
        return not self == other


class FakePluginContext(MutableMapping[str, Any]):
    """In-memory plugin context for testing handlers in isolation.

    The context provides an in-memory key-value store, structured log
    collection, and a clock function.  It behaves as a mutable mapping over
    the key-value store, while the same underlying dictionary is available as
    ``storage``, ``data``, and ``kv`` for handler and test convenience.
    """

    storage: dict[str, Any]
    data: dict[str, Any]
    kv: dict[str, Any]
    clock: Callable[[], Any]
    logs: list[LogEntry]

    def __init__(
        self,
        clock: Callable[[], Any] | Mapping[str, Any] | None = None,
        *,
        storage: Mapping[str, Any] | None = None,
        initial_data: Mapping[str, Any] | None = None,
    ) -> None:
        """Create a fake context.

        ``clock`` may be a zero-argument callable, an object exposing a
        callable ``now()`` method, or a mapping used as initial storage.  The
        default clock uses :func:`time.time`.
        """

        if isinstance(clock, Mapping):
            if storage is None:
                storage = clock
            clock = None

        self.clock = time.time
        if clock is not None:
            if callable(clock):
                self.clock = clock
            else:
                now_method = getattr(clock, "now", None)
                if not callable(now_method):
                    raise TypeError(
                        "clock must be callable or expose a callable now() method"
                    )
                self.clock = now_method

        values: dict[str, Any] = {}
        if initial_data is not None:
            values.update(initial_data)
        if storage is not None:
            values.update(storage)
        self.storage = values
        self.data = self.storage
        self.kv = self.storage
        self.logs = []

    def now(self) -> Any:
        """Return the current value from the injected clock."""

        return self.clock()

    def get(self, key: str, default: Any = None) -> Any:
        """Return the stored value for ``key`` or ``default`` when absent."""

        return self.storage.get(key, default)

    def set(self, key: str, value: Any) -> None:
        """Store ``value`` under ``key``."""

        self.storage[key] = value

    def delete(self, key: str) -> bool:
        """Delete ``key`` and return whether a value was present."""

        if key not in self.storage:
            return False
        del self.storage[key]
        return True

    def has(self, key: str) -> bool:
        """Return whether ``key`` exists in the key-value store."""

        return key in self.storage

    def clear(self) -> None:
        """Remove all key-value entries without clearing captured logs."""

        self.storage.clear()

    def clear_logs(self) -> None:
        """Remove all captured log entries."""

        self.logs.clear()

    def reset(self) -> None:
        """Clear both the key-value store and captured log entries."""

        self.clear()
        self.clear_logs()

    def log(self, level: str, message: str) -> LogEntry:
        """Capture one log entry and return it."""

        entry = LogEntry(str(level), str(message))
        self.logs.append(entry)
        return entry

    def debug(self, message: str) -> LogEntry:
        """Capture a debug-level log message."""

        return self.log("debug", message)

    def info(self, message: str) -> LogEntry:
        """Capture an info-level log message."""

        return self.log("info", message)

    def warning(self, message: str) -> LogEntry:
        """Capture a warning-level log message."""

        return self.log("warning", message)

    def warn(self, message: str) -> LogEntry:
        """Alias for :meth:`warning`."""

        return self.warning(message)

    def error(self, message: str) -> LogEntry:
        """Capture an error-level log message."""

        return self.log("error", message)

    def critical(self, message: str) -> LogEntry:
        """Capture a critical-level log message."""

        return self.log("critical", message)

    def __getitem__(self, key: str) -> Any:
        return self.storage[key]

    def __setitem__(self, key: str, value: Any) -> None:
        self.storage[key] = value

    def __delitem__(self, key: str) -> None:
        del self.storage[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self.storage)

    def __len__(self) -> int:
        return len(self.storage)


@dataclass(frozen=True, slots=True)
class NodeRunResult:
    """Structured result returned by :meth:`PluginTestHarness.run`."""

    output: Any = None
    duration_ms: float = 0.0
    error: Exception | None = None

    @property
    def ok(self) -> bool:
        """Return whether the handler completed without raising."""

        return self.error is None

    @property
    def succeeded(self) -> bool:
        """Alias for :attr:`ok`."""

        return self.ok

    def raise_for_error(self) -> Any:
        """Re-raise a captured error, or return the output when successful."""

        if self.error is not None:
            raise self.error
        return self.output


class RecordedCall(NamedTuple):
    """An immutable record of one wrapped call's arguments."""

    args: tuple[Any, ...]
    kwargs: dict[str, Any]


class CallRecordingWrapper(Protocol[P, R]):
    """Callable returned by :func:`record_calls` with call history attributes."""

    calls: list[RecordedCall]
    call_args_list: list[RecordedCall]
    call_count: int
    last_call: RecordedCall | None

    def reset(self) -> None:
        """Clear recorded calls and reset the call count."""

        ...

    def __call__(self, *args: P.args, **kwargs: P.kwargs) -> R:
        """Invoke the wrapped callable."""

        ...


def record_calls(
    func: Callable[P, R],
    calls: list[RecordedCall] | None = None,
) -> CallRecordingWrapper[P, R]:
    """Wrap ``func`` and record each call's arguments and total count.

    The returned callable exposes ``calls`` and ``call_args_list`` (the same
    list of :class:`RecordedCall` records), ``call_count``, ``last_call``,
    and ``reset()``.  Metadata and signature information are preserved with
    :func:`functools.wraps`, so wrapped handlers remain compatible with the
    harness's signature adaptation.
    """

    recorded = calls if calls is not None else []

    @wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        call = RecordedCall(tuple(args), dict(kwargs))
        recorded.append(call)
        wrapper_attrs = cast(Any, wrapper)
        wrapper_attrs.call_count = len(recorded)
        wrapper_attrs.last_call = call
        return func(*args, **kwargs)

    def reset() -> None:
        recorded.clear()
        wrapper_attrs = cast(Any, wrapper)
        wrapper_attrs.call_count = 0
        wrapper_attrs.last_call = None

    result = cast(CallRecordingWrapper[P, R], wrapper)
    result.calls = recorded
    result.call_args_list = recorded
    result.call_count = len(recorded)
    result.last_call = recorded[-1] if recorded else None
    result.reset = reset
    return result


def make_manifest(
    name: str = "demo-plugin",
    version: str = "1.0.0",
    capabilities: Iterable[str] | None = None,
    *,
    api_version: str = "1.0",
    description: str = "Test plugin",
    author: str = "FlowForge",
    entry_point: str | None = None,
    min_flowforge_version: str | None = "0.6.0",
) -> PluginManifest:
    """Construct a valid :class:`PluginManifest` with sensible test defaults.

    When ``entry_point`` is omitted, a valid ``module:manifest`` value is
    derived from ``name``.  ``capabilities`` defaults to an empty set, and the
    returned manifest can still be validated normally by passing any explicit
    keyword override.
    """

    if entry_point is None:
        if isinstance(name, str):
            module_name = name.replace("-", "_")
            if not module_name or not (
                module_name[0].isalpha() or module_name[0] == "_"
            ):
                module_name = f"plugin_{module_name}"
        else:
            module_name = "plugin"
        entry_point = f"{module_name}:manifest"

    return PluginManifest(
        name=name,
        version=version,
        api_version=api_version,
        description=description,
        author=author,
        entry_point=entry_point,
        capabilities=frozenset() if capabilities is None else capabilities,
        min_flowforge_version=min_flowforge_version,
    )


def _invoke_handler(
    handler: Callable[..., Any],
    params: Mapping[str, Any],
    context: FakePluginContext,
) -> Any:
    """Invoke a handler with one or two arguments based on its signature."""

    try:
        signature = inspect.signature(handler)
    except (TypeError, ValueError):
        return handler(params)

    context_parameter = signature.parameters.get("context")
    if (
        context_parameter is not None
        and context_parameter.kind is inspect.Parameter.KEYWORD_ONLY
    ):
        try:
            signature.bind(params, context=context)
        except TypeError:
            pass
        else:
            return handler(params, context=context)

    try:
        signature.bind(params, context)
    except TypeError:
        return handler(params)
    return handler(params, context)


class PluginTestHarness:
    """Execute one :class:`PluginNodeSpec` handler and capture its outcome.

    The harness records timing and catches handler exceptions as structured
    results by default.  Set ``raise_on_error=True`` to re-raise the original
    exception instead.  Handlers may accept either ``(params,)`` or
    ``(params, context)``; the calling convention is detected with
    :func:`inspect.signature`.
    """

    def __init__(
        self,
        spec: PluginNodeSpec,
        context: FakePluginContext | None = None,
        *,
        raise_on_error: bool = False,
        clock: Callable[[], Any] | None = None,
    ) -> None:
        """Bind the harness to ``spec`` and an optional fake context."""

        if not callable(getattr(spec, "handler", None)):
            raise TypeError("spec must expose a callable handler")
        self.spec = spec
        self.context = context if context is not None else FakePluginContext(clock=clock)
        self.raise_on_error = bool(raise_on_error)

    def run(
        self,
        params: Mapping[str, Any] | None = None,
        *,
        context: FakePluginContext | None = None,
    ) -> NodeRunResult:
        """Run the spec handler once and return a :class:`NodeRunResult`."""

        payload: Mapping[str, Any] = {} if params is None else params
        active_context = self.context if context is None else context
        started = time.perf_counter()
        try:
            output = _invoke_handler(self.spec.handler, payload, active_context)
        except Exception as exc:
            duration_ms = (time.perf_counter() - started) * 1000.0
            if self.raise_on_error:
                raise
            return NodeRunResult(duration_ms=duration_ms, error=exc)

        duration_ms = (time.perf_counter() - started) * 1000.0
        return NodeRunResult(output=output, duration_ms=duration_ms)


def _format_key_path(path: str, key: Any) -> str:
    """Build a readable dotted or indexed path for a mapping key."""

    if isinstance(key, str) and key.isidentifier():
        return f"{path}.{key}"
    return f"{path}[{key!r}]"


def _collect_subset_mismatches(
    expected: Any,
    actual: Any,
    path: str,
) -> list[str]:
    """Return human-readable differences between an expected subset and actual."""

    if isinstance(expected, Mapping):
        if not isinstance(actual, Mapping):
            return [
                f"{path}: expected mapping {expected!r}, "
                f"got {type(actual).__name__} {actual!r}"
            ]
        mismatches: list[str] = []
        for key, expected_value in expected.items():
            key_path = _format_key_path(path, key)
            if key not in actual:
                mismatches.append(f"{key_path}: missing (expected {expected_value!r})")
                continue
            mismatches.extend(
                _collect_subset_mismatches(expected_value, actual[key], key_path)
            )
        return mismatches

    if isinstance(expected, (list, tuple)):
        if not isinstance(actual, (list, tuple)):
            return [
                f"{path}: expected {type(expected).__name__} {expected!r}, "
                f"got {type(actual).__name__} {actual!r}"
            ]
        if len(expected) != len(actual):
            return [f"{path}: expected length {len(expected)}, got {len(actual)}"]
        mismatches = []
        for index, (expected_item, actual_item) in enumerate(
            zip(expected, actual, strict=True)
        ):
            mismatches.extend(
                _collect_subset_mismatches(
                    expected_item,
                    actual_item,
                    f"{path}[{index}]",
                )
            )
        return mismatches

    if actual != expected:
        return [f"{path}: expected {expected!r}, got {actual!r}"]
    return []


def assert_node_output(
    spec: PluginNodeSpec,
    params: Mapping[str, Any] | None,
    expected_subset: Any,
    *,
    context: FakePluginContext | None = None,
) -> Any:
    """Assert that a node handler's output contains ``expected_subset``.

    Mappings are matched recursively so extra keys in the output are allowed;
    sequences must have the same length and are matched element by element.
    On failure, a detailed :class:`AssertionError` reports every mismatch path.
    The full output is returned when the assertion succeeds.
    """

    harness = PluginTestHarness(spec, context=context)
    result = harness.run(params)
    if result.error is not None:
        raise AssertionError(
            f"Node {spec.node_type!r} raised "
            f"{type(result.error).__name__}: {result.error}"
        ) from result.error

    mismatches = _collect_subset_mismatches(expected_subset, result.output, "output")
    if mismatches:
        details = "\n".join(f"  - {mismatch}" for mismatch in mismatches)
        raise AssertionError(
            f"Node {spec.node_type!r} output did not match expected subset:\n{details}"
        )
    return result.output


def _expected_exception_label(
    expected_exception: type[BaseException] | tuple[type[BaseException], ...],
) -> str:
    """Return a readable label for one or more exception classes."""

    if isinstance(expected_exception, tuple):
        return " or ".join(item.__name__ for item in expected_exception)
    return expected_exception.__name__


def assert_node_raises(
    spec: PluginNodeSpec,
    params: Mapping[str, Any] | None = None,
    expected_exception: type[BaseException] | tuple[type[BaseException], ...] = Exception,
    *,
    context: FakePluginContext | None = None,
) -> BaseException:
    """Assert that a node handler raises an expected exception type.

    The matching exception instance is returned for further assertions.  A
    missing exception or an exception outside ``expected_exception`` causes an
    :class:`AssertionError` with a clear explanation.
    """

    harness = PluginTestHarness(spec, context=context)
    result = harness.run(params)
    if result.error is None:
        raise AssertionError(
            f"Node {spec.node_type!r} did not raise; returned {result.output!r}"
        )
    if not isinstance(result.error, expected_exception):
        expected_label = _expected_exception_label(expected_exception)
        raise AssertionError(
            f"Node {spec.node_type!r} raised "
            f"{type(result.error).__name__}: {result.error}; expected {expected_label}"
        ) from result.error
    return result.error


__all__ = [
    "CallRecordingWrapper",
    "FakePluginContext",
    "LogEntry",
    "NodeRunResult",
    "PluginTestHarness",
    "RecordedCall",
    "assert_node_output",
    "assert_node_raises",
    "make_manifest",
    "record_calls",
]
