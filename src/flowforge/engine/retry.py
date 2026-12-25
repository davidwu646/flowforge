"""Retry and exponential backoff policy for node execution."""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from math import isfinite

from ..domain.errors import ValidationError


def _require_number(name: str, value: object, *, minimum: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValidationError(
            f"RetryPolicy.{name} must be a number",
            details={"field": name, "value": repr(value)},
        )
    number = float(value)
    if not isfinite(number) or number < minimum:
        raise ValidationError(
            f"RetryPolicy.{name} must be a finite number >= {minimum}",
            details={"field": name, "value": repr(value)},
        )
    return number


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """Retry configuration with injectable sleep and random functions.

    ``max_attempts`` is the total number of attempts, including the initial one.
    ``jitter`` is a fraction in ``[0, 1]`` added to the capped exponential
    delay as ``base_delay * jitter * random_fn()``.
    """

    max_attempts: int = 1
    initial_delay: float = 0.1
    multiplier: float = 2.0
    max_delay: float = 10.0
    jitter: float = 0.0
    sleep_fn: Callable[[float], None] = field(
        default=time.sleep,
        repr=False,
        compare=False,
    )
    random_fn: Callable[[], float] = field(
        default=random.random,
        repr=False,
        compare=False,
    )

    def __post_init__(self) -> None:
        if (
            isinstance(self.max_attempts, bool)
            or not isinstance(self.max_attempts, int)
            or self.max_attempts < 1
        ):
            raise ValidationError(
                "RetryPolicy.max_attempts must be an integer >= 1",
                details={"field": "max_attempts", "value": repr(self.max_attempts)},
            )
        initial_delay = _require_number(
            "initial_delay", self.initial_delay, minimum=0.0
        )
        multiplier = _require_number("multiplier", self.multiplier, minimum=1.0)
        max_delay = _require_number("max_delay", self.max_delay, minimum=0.0)
        jitter = _require_number("jitter", self.jitter, minimum=0.0)
        if jitter > 1.0:
            raise ValidationError(
                "RetryPolicy.jitter must be between 0 and 1",
                details={"field": "jitter", "value": repr(self.jitter)},
            )
        if not callable(self.sleep_fn):
            raise ValidationError(
                "RetryPolicy.sleep_fn must be callable",
                details={"field": "sleep_fn", "value": repr(self.sleep_fn)},
            )
        if not callable(self.random_fn):
            raise ValidationError(
                "RetryPolicy.random_fn must be callable",
                details={"field": "random_fn", "value": repr(self.random_fn)},
            )
        object.__setattr__(self, "initial_delay", initial_delay)
        object.__setattr__(self, "multiplier", multiplier)
        object.__setattr__(self, "max_delay", max_delay)
        object.__setattr__(self, "jitter", jitter)

    def delay_for(self, failed_attempt: int) -> float:
        """Return the capped backoff delay after a 1-based failed attempt."""

        if (
            isinstance(failed_attempt, bool)
            or not isinstance(failed_attempt, int)
            or failed_attempt < 1
        ):
            raise ValidationError(
                "failed_attempt must be an integer >= 1",
                details={"field": "failed_attempt", "value": repr(failed_attempt)},
            )

        base_delay = min(self.max_delay, self.initial_delay)
        for _ in range(1, failed_attempt):
            if base_delay >= self.max_delay:
                break
            base_delay = min(self.max_delay, base_delay * self.multiplier)

        if base_delay == 0.0 or self.jitter == 0.0:
            return base_delay

        sample = float(self.random_fn())
        if not isfinite(sample):
            sample = 0.0
        sample = min(1.0, max(0.0, sample))
        return min(
            self.max_delay,
            base_delay + base_delay * self.jitter * sample,
        )
