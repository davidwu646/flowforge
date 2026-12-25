"""Injectable wait node with duration validation and hard caps."""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from typing import Any

from ..engine.context import ExecutionContext
from .errors import NodeConfigError


class DelayWaitNode:
    """Configurable wait handler backed by an injectable sleep function."""

    def __init__(
        self,
        sleep_fn: Callable[[float], Any] | None = None,
        *,
        max_seconds: float = 300.0,
    ) -> None:
        if sleep_fn is not None and not callable(sleep_fn):
            raise NodeConfigError(
                "sleep_fn must be callable",
                details={"value_type": type(sleep_fn).__name__},
            )
        max_seconds = _validate_number(
            max_seconds,
            field="max_seconds",
            minimum=0.0,
            maximum=86400.0,
        )
        self._sleep = time.sleep if sleep_fn is None else sleep_fn
        self._max_seconds = max_seconds

    def __call__(self, context: ExecutionContext) -> dict[str, float]:
        config = context.config
        raw_seconds = config.get("seconds", config.get("duration"))
        if raw_seconds is None:
            raise NodeConfigError(
                "delay/wait requires 'seconds'",
                details={"kind": "wait", "field": "seconds"},
            )
        seconds = _validate_number(
            raw_seconds,
            field="seconds",
            minimum=0.0,
            maximum=self._max_seconds,
        )
        self._sleep(seconds)
        return {"waited_seconds": seconds}


def _validate_number(
    value: object,
    *,
    field: str,
    minimum: float,
    maximum: float,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise NodeConfigError(
            f"{field} must be a finite number",
            details={"field": field, "value": repr(value)},
        )
    number = float(value)
    if not math.isfinite(number) or number < minimum or number > maximum:
        raise NodeConfigError(
            f"{field} must be between {minimum} and {maximum}",
            details={
                "field": field,
                "value": repr(value),
                "minimum": minimum,
                "maximum": maximum,
            },
        )
    return number


def wait(context: ExecutionContext) -> dict[str, float]:
    """Default wait handler using ``time.sleep`` and a 300-second cap."""

    return DelayWaitNode()(context)


def register_handlers(registry: Any, *, sleep_fn: Callable[[float], Any] | None = None) -> None:
    registry.register_kind("delay", "wait", DelayWaitNode(sleep_fn), default=True)
