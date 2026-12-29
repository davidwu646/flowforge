"""Guards for validating and invoking plugins safely."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class GuardPolicy:
    """Policy controlling which plugin invocations are permitted."""

    max_input_bytes: int = 1_000_000
    timeout_seconds: float = 30.0
    allowed_permissions: frozenset[str] | None = None
    require_enabled: bool = True

    def __post_init__(self) -> None:
        """Validate policy limits."""
        if self.max_input_bytes < 0:
            raise ValueError("max_input_bytes must be non-negative")
        if self.timeout_seconds < 0:
            raise ValueError("timeout_seconds must be non-negative")


@dataclass(frozen=True)
class GuardDecision:
    """Result of evaluating a plugin invocation against a policy."""

    allowed: bool
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class InvocationResult:
    """Result returned when a guarded plugin invocation succeeds."""

    value: Any
    duration_seconds: float
    decision: GuardDecision


class PluginGuardError(ValueError):
    """Raised when a plugin invocation is blocked or times out."""

    def __init__(
        self,
        reasons: Iterable[str] | str = (),
        *,
        message: str | None = None,
    ) -> None:
        """Create an error carrying the reasons that blocked the invocation."""
        normalized = (reasons,) if isinstance(reasons, str) else tuple(reasons)
        self.reasons: tuple[str, ...] = normalized
        if message is None:
            message = "; ".join(normalized) or "plugin invocation blocked"
        super().__init__(message)


class PluginInvocationGuard:
    """Validate plugin metadata and invoke plugins under a guard policy."""

    def __init__(
        self,
        policy: GuardPolicy | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Create a guard using the supplied policy and clock."""
        self.policy = policy if policy is not None else GuardPolicy()
        self.clock = clock

    def check(
        self,
        *,
        enabled: bool,
        permissions: Iterable[str],
        healthy: bool,
        payload: bytes | str | None,
    ) -> GuardDecision:
        """Evaluate every policy check and return the combined decision."""
        reasons: list[str] = []

        if self.policy.require_enabled and not enabled:
            reasons.append("plugin is disabled")

        permission_set = set(permissions)
        if self.policy.allowed_permissions is not None:
            disallowed = sorted(
                permission_set - set(self.policy.allowed_permissions)
            )
            if disallowed:
                reasons.append(
                    f"permissions not allowed: {', '.join(disallowed)}"
                )

        if not healthy:
            reasons.append("plugin is unhealthy")

        payload_size = self._payload_size(payload)
        if (
            payload_size is not None
            and payload_size > self.policy.max_input_bytes
        ):
            reasons.append(
                "payload too large: "
                f"{payload_size} bytes exceeds "
                f"max_input_bytes={self.policy.max_input_bytes}"
            )

        return GuardDecision(allowed=not reasons, reasons=tuple(reasons))

    def invoke(
        self,
        fn: Callable[..., Any],
        /,
        *args: Any,
        enabled: bool = True,
        permissions: Iterable[str] = (),
        healthy: bool = True,
        payload: bytes | str | None = None,
        **kwargs: Any,
    ) -> InvocationResult:
        """Validate and invoke ``fn``, enforcing the configured timeout."""
        decision = self.check(
            enabled=enabled,
            permissions=permissions,
            healthy=healthy,
            payload=payload,
        )
        if not decision.allowed:
            raise PluginGuardError(decision.reasons)

        started_at = self.clock()
        value = fn(*args, **kwargs)
        duration_seconds = self.clock() - started_at

        if duration_seconds > self.policy.timeout_seconds:
            reason = (
                "invocation timed out: "
                f"elapsed {duration_seconds}s exceeds "
                f"timeout_seconds={self.policy.timeout_seconds}"
            )
            raise PluginGuardError((reason,))

        return InvocationResult(
            value=value,
            duration_seconds=duration_seconds,
            decision=decision,
        )

    @staticmethod
    def _payload_size(payload: bytes | str | None) -> int | None:
        if payload is None:
            return None
        if isinstance(payload, str):
            return len(payload.encode("utf-8"))
        if isinstance(payload, bytes):
            return len(payload)
        raise TypeError("payload must be bytes, str, or None")
