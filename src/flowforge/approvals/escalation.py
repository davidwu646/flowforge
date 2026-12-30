"""Escalation, reminder backoff, delegation, and out-of-office routing."""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from threading import RLock
from typing import Any

from .errors import EscalationValidationError
from .models import (
    MAX_APPROVERS,
    ApprovalState,
    ensure_utc,
    utc_now,
    validate_identifier,
)
from .service import ApprovalService, ApprovalClock

DEFAULT_REMIND_AFTER = timedelta(hours=1)
DEFAULT_ESCALATE_AFTER = timedelta(hours=4)
DEFAULT_MAX_REMINDER_INTERVAL = timedelta(hours=24)
DEFAULT_MAX_REMINDERS = 10
MAX_ESCALATIONS = 1_000


class ExpiryAction(StrEnum):
    """Action taken when an approval request reaches its expiry time."""

    AUTO_REJECT = "auto_reject"
    AUTO_APPROVE = "auto_approve"
    LEAVE = "leave"


class EscalationActionType(StrEnum):
    """Actions produced by an escalation scan."""

    REMIND = "remind"
    ESCALATE = "escalate"
    EXPIRE = "expire"


def _coerce_expiry_action(value: object) -> ExpiryAction:
    if isinstance(value, ExpiryAction):
        return value
    if not isinstance(value, str):
        raise EscalationValidationError(
            "expiry_action must be an ExpiryAction or string",
            details={"field": "expiry_action", "value_type": type(value).__name__},
        )
    try:
        return ExpiryAction(value.strip().lower().replace("-", "_"))
    except ValueError as exc:
        raise EscalationValidationError(
            "expiry_action must be auto_reject, auto_approve, or leave",
            details={"field": "expiry_action"},
        ) from exc


def _coerce_action_type(value: object) -> EscalationActionType:
    if isinstance(value, EscalationActionType):
        return value
    if not isinstance(value, str):
        raise EscalationValidationError(
            "action_type must be an EscalationActionType or string",
            details={"field": "action_type", "value_type": type(value).__name__},
        )
    try:
        return EscalationActionType(value.strip().lower())
    except ValueError as exc:
        raise EscalationValidationError(
            "action_type must be remind, escalate, or expire",
            details={"field": "action_type"},
        ) from exc


def _coerce_duration(
    value: object,
    *,
    field_name: str,
    allow_zero: bool = False,
) -> timedelta:
    if isinstance(value, timedelta):
        duration = value
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        if not math.isfinite(float(value)):
            raise EscalationValidationError(f"{field_name} must be finite")
        duration = timedelta(seconds=float(value))
    else:
        raise EscalationValidationError(
            f"{field_name} must be a timedelta or number of seconds",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    minimum_ok = duration >= timedelta(0) if allow_zero else duration > timedelta(0)
    if not minimum_ok:
        comparator = "non-negative" if allow_zero else "positive"
        raise EscalationValidationError(f"{field_name} must be {comparator}")
    return duration


def _normalize_groups(values: object, *, field_name: str) -> tuple[str, ...]:
    if values is None:
        return ()
    if isinstance(values, (str, bytes, bytearray)) or not isinstance(values, Iterable):
        raise EscalationValidationError(
            f"{field_name} must be an iterable of group identifiers",
            details={"field": field_name, "value_type": type(values).__name__},
        )
    normalized: list[str] = []
    seen: set[str] = set()
    for value in values:
        group_id = validate_identifier(value, field_name=field_name)
        if group_id not in seen:
            seen.add(group_id)
            normalized.append(group_id)
    if len(normalized) > MAX_APPROVERS:
        raise EscalationValidationError(
            f"{field_name} must contain at most {MAX_APPROVERS} groups"
        )
    return tuple(normalized)


@dataclass(frozen=True, slots=True)
class EscalationPolicy:
    """Policy controlling reminders, escalation levels, and expiry behavior."""

    remind_after: timedelta = DEFAULT_REMIND_AFTER
    escalate_after: timedelta = DEFAULT_ESCALATE_AFTER
    escalate_to_groups: tuple[str, ...] = ()
    max_escalations: int = 1
    expiry_action: ExpiryAction = ExpiryAction.AUTO_REJECT
    backoff_multiplier: float = 2.0
    max_reminder_interval: timedelta | None = None
    max_reminders: int = DEFAULT_MAX_REMINDERS

    def __post_init__(self) -> None:
        remind_after = _coerce_duration(self.remind_after, field_name="remind_after")
        escalate_after = _coerce_duration(self.escalate_after, field_name="escalate_after")
        object.__setattr__(self, "remind_after", remind_after)
        object.__setattr__(self, "escalate_after", escalate_after)
        object.__setattr__(
            self,
            "escalate_to_groups",
            _normalize_groups(self.escalate_to_groups, field_name="escalate_to_groups"),
        )
        if (
            isinstance(self.max_escalations, bool)
            or not isinstance(self.max_escalations, int)
            or self.max_escalations < 0
            or self.max_escalations > MAX_ESCALATIONS
        ):
            raise EscalationValidationError(
                f"max_escalations must be between 0 and {MAX_ESCALATIONS}"
            )
        object.__setattr__(self, "expiry_action", _coerce_expiry_action(self.expiry_action))
        if (
            isinstance(self.backoff_multiplier, bool)
            or not isinstance(self.backoff_multiplier, (int, float))
            or not math.isfinite(float(self.backoff_multiplier))
            or float(self.backoff_multiplier) < 1.0
            or float(self.backoff_multiplier) > 100.0
        ):
            raise EscalationValidationError(
                "backoff_multiplier must be a finite number between 1.0 and 100.0"
            )
        object.__setattr__(self, "backoff_multiplier", float(self.backoff_multiplier))
        if self.max_reminder_interval is None:
            max_interval = max(remind_after, DEFAULT_MAX_REMINDER_INTERVAL)
        else:
            max_interval = _coerce_duration(
                self.max_reminder_interval,
                field_name="max_reminder_interval",
            )
            if max_interval < remind_after:
                raise EscalationValidationError(
                    "max_reminder_interval must be at least remind_after"
                )
        object.__setattr__(self, "max_reminder_interval", max_interval)
        if (
            isinstance(self.max_reminders, bool)
            or not isinstance(self.max_reminders, int)
            or self.max_reminders < 0
            or self.max_reminders > 10_000
        ):
            raise EscalationValidationError("max_reminders must be between 0 and 10000")

    def reminder_due_at(self, created_at: datetime, reminder_index: int) -> datetime:
        """Return the due time for a zero-based reminder using capped backoff.

        The first reminder uses ``remind_after``. Each subsequent interval is
        multiplied by ``backoff_multiplier`` and capped at
        ``max_reminder_interval``.
        """

        normalized_created = ensure_utc(created_at, field_name="created_at")
        if (
            isinstance(reminder_index, bool)
            or not isinstance(reminder_index, int)
            or reminder_index < 0
        ):
            raise EscalationValidationError("reminder_index must be a non-negative integer")
        interval = self.remind_after
        elapsed = timedelta(0)
        for _ in range(reminder_index + 1):
            elapsed += interval
            next_interval = interval * self.backoff_multiplier
            interval = min(next_interval, self.max_reminder_interval)
        return normalized_created + elapsed

    @property
    def expiry_target_state(self) -> ApprovalState | None:
        """Return the state applied by an expiry action, or ``None`` to leave it."""

        if self.expiry_action is ExpiryAction.AUTO_APPROVE:
            return ApprovalState.APPROVED
        if self.expiry_action is ExpiryAction.AUTO_REJECT:
            return ApprovalState.REJECTED
        return None


@dataclass(frozen=True, slots=True)
class EscalationAction:
    """Immutable action produced by :meth:`EscalationEngine.scan`."""

    action_type: EscalationActionType
    request_id: str
    due_at: datetime
    version: int = 1
    groups: tuple[str, ...] = ()
    target_state: ApprovalState | None = None
    reminder_number: int | None = None
    escalation_number: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "action_type", _coerce_action_type(self.action_type))
        object.__setattr__(
            self,
            "request_id",
            validate_identifier(self.request_id, field_name="action.request_id"),
        )
        object.__setattr__(
            self,
            "due_at",
            ensure_utc(self.due_at, field_name="action.due_at"),
        )
        if isinstance(self.version, bool) or not isinstance(self.version, int) or self.version < 1:
            raise EscalationValidationError("action.version must be a positive integer")
        object.__setattr__(self, "groups", _normalize_groups(self.groups, field_name="action.groups"))
        if self.target_state is not None:
            try:
                raw_target = (
                    self.target_state.value
                    if isinstance(self.target_state, ApprovalState)
                    else str(self.target_state).strip().lower()
                )
                object.__setattr__(self, "target_state", ApprovalState(raw_target))
            except ValueError as exc:
                raise EscalationValidationError("action.target_state is invalid") from exc
        if self.reminder_number is not None and (
            isinstance(self.reminder_number, bool)
            or not isinstance(self.reminder_number, int)
            or self.reminder_number < 1
        ):
            raise EscalationValidationError("action.reminder_number must be positive")
        if self.escalation_number is not None and (
            isinstance(self.escalation_number, bool)
            or not isinstance(self.escalation_number, int)
            or self.escalation_number < 1
        ):
            raise EscalationValidationError("action.escalation_number must be positive")

    @property
    def kind(self) -> EscalationActionType:
        """Alias for ``action_type``."""

        return self.action_type

    @property
    def action(self) -> EscalationActionType:
        """Alias for ``action_type``."""

        return self.action_type

    @property
    def scheduled_for(self) -> datetime:
        """Alias for ``due_at``."""

        return self.due_at

    def to_dict(self) -> dict[str, Any]:
        """Serialize the action to JSON-compatible primitives."""

        return {
            "action_type": self.action_type.value,
            "request_id": self.request_id,
            "due_at": self.due_at.isoformat(),
            "version": self.version,
            "groups": list(self.groups),
            "target_state": None if self.target_state is None else self.target_state.value,
            "reminder_number": self.reminder_number,
            "escalation_number": self.escalation_number,
        }


def _clock_value(clock: ApprovalClock | None) -> datetime:
    if clock is None:
        return utc_now()
    raw = clock() if callable(clock) else clock.now()
    return ensure_utc(raw, field_name="clock")


class EscalationEngine:
    """Pure scanner and apply loop for approval reminders and escalation.

    ``scan`` never mutates requests. ``apply`` records history and state
    transitions through the approval service, then invokes the supplied
    notifier with each applied action.
    """

    def __init__(
        self,
        service: ApprovalService,
        policy: EscalationPolicy | None = None,
        *,
        clock: ApprovalClock | None = None,
    ) -> None:
        if not isinstance(service, ApprovalService):
            raise TypeError("service must be an ApprovalService")
        if policy is not None and not isinstance(policy, EscalationPolicy):
            raise TypeError("policy must be an EscalationPolicy or None")
        if clock is not None and not callable(clock) and not callable(getattr(clock, "now", None)):
            raise TypeError("clock must be callable or expose now()")
        self._service = service
        self._policy = EscalationPolicy() if policy is None else policy
        self._clock = clock

    @property
    def policy(self) -> EscalationPolicy:
        """Return the engine's immutable escalation policy."""

        return self._policy

    def _now(self, explicit: datetime | None = None) -> datetime:
        if explicit is not None:
            return ensure_utc(explicit, field_name="now")
        if self._clock is None:
            return self._service.current_time()
        return _clock_value(self._clock)

    def scan(self, now: datetime | None = None) -> tuple[EscalationAction, ...]:
        """Return due actions for all open requests without mutating state."""

        scan_time = self._now(now)
        actions: list[EscalationAction] = []
        for request in self._service.snapshot():
            if not request.is_open:
                continue
            if request.expires_at <= scan_time:
                target = self._policy.expiry_target_state
                if target is None:
                    continue
                actions.append(
                    EscalationAction(
                        action_type=EscalationActionType.EXPIRE,
                        request_id=request.request_id,
                        due_at=request.expires_at,
                        version=request.version,
                        target_state=target,
                    )
                )
                continue

            escalation_number = len(request.escalation_history) + 1
            if (
                self._policy.escalate_to_groups
                and escalation_number <= self._policy.max_escalations
            ):
                anchor = (
                    request.escalation_history[-1].escalated_at
                    if request.escalation_history
                    else request.created_at
                )
                escalation_due = anchor + self._policy.escalate_after
                if scan_time >= escalation_due:
                    actions.append(
                        EscalationAction(
                            action_type=EscalationActionType.ESCALATE,
                            request_id=request.request_id,
                            due_at=escalation_due,
                            version=request.version,
                            groups=self._policy.escalate_to_groups,
                            escalation_number=escalation_number,
                        )
                    )
                    continue

            reminder_number = len(request.reminder_history) + 1
            if reminder_number <= self._policy.max_reminders:
                reminder_anchor = (
                    request.escalation_history[-1].escalated_at
                    if request.escalation_history
                    else request.created_at
                )
                reminder_due = self._policy.reminder_due_at(
                    reminder_anchor,
                    reminder_number - 1,
                )
                if scan_time >= reminder_due:
                    actions.append(
                        EscalationAction(
                            action_type=EscalationActionType.REMIND,
                            request_id=request.request_id,
                            due_at=reminder_due,
                            version=request.version,
                            reminder_number=reminder_number,
                        )
                    )
        return tuple(actions)

    def apply(
        self,
        actions: Iterable[EscalationAction],
        notifier: Callable[[EscalationAction], None],
        *,
        now: datetime | None = None,
    ) -> tuple[EscalationAction, ...]:
        """Apply scanned actions, record history, and notify for each action."""

        if not callable(notifier):
            raise TypeError("notifier must be callable")
        if isinstance(actions, (str, bytes, bytearray)) or not isinstance(actions, Iterable):
            raise TypeError("actions must be an iterable of EscalationAction")
        applied_at = self._now(now)
        applied: list[EscalationAction] = []
        for action in actions:
            if not isinstance(action, EscalationAction):
                raise TypeError("actions must contain only EscalationAction objects")
            self._service._apply_escalation_action(action, applied_at=applied_at)
            notifier(action)
            applied.append(action)
        return tuple(applied)


def _normalize_optional_scope(value: object, *, field_name: str) -> str | None:
    if value is None:
        return None
    return validate_identifier(value, field_name=field_name)


def _validate_optional_window(
    starts_at: datetime | None,
    ends_at: datetime | None,
    *,
    prefix: str,
) -> tuple[datetime | None, datetime | None]:
    normalized_start = (
        None if starts_at is None else ensure_utc(starts_at, field_name=f"{prefix}.starts_at")
    )
    normalized_end = (
        None if ends_at is None else ensure_utc(ends_at, field_name=f"{prefix}.ends_at")
    )
    if normalized_start is not None and normalized_end is not None and normalized_end <= normalized_start:
        raise EscalationValidationError(
            f"{prefix}.ends_at must be later than starts_at"
        )
    return normalized_start, normalized_end


def _scope_matches(
    rule_tenant: str | None,
    rule_workflow: str | None,
    tenant_id: str | None,
    workflow_id: str | None,
) -> bool:
    if rule_tenant is not None and rule_tenant != tenant_id:
        return False
    if rule_workflow is not None and rule_workflow != workflow_id:
        return False
    return True


@dataclass(frozen=True, slots=True)
class Delegate:
    """Delegation rule mapping one approver to another during a valid window."""

    delegator: str
    delegate: str
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    tenant_id: str | None = None
    workflow_id: str | None = None
    enabled: bool = True

    def __post_init__(self) -> None:
        delegator = validate_identifier(self.delegator, field_name="delegate.delegator")
        delegate = validate_identifier(self.delegate, field_name="delegate.delegate")
        if delegator == delegate:
            raise EscalationValidationError("delegate must differ from delegator")
        object.__setattr__(self, "delegator", delegator)
        object.__setattr__(self, "delegate", delegate)
        starts_at, ends_at = _validate_optional_window(
            self.starts_at,
            self.ends_at,
            prefix="delegate",
        )
        object.__setattr__(self, "starts_at", starts_at)
        object.__setattr__(self, "ends_at", ends_at)
        object.__setattr__(
            self,
            "tenant_id",
            _normalize_optional_scope(self.tenant_id, field_name="delegate.tenant_id"),
        )
        object.__setattr__(
            self,
            "workflow_id",
            _normalize_optional_scope(self.workflow_id, field_name="delegate.workflow_id"),
        )
        if not isinstance(self.enabled, bool):
            raise EscalationValidationError("delegate.enabled must be a boolean")

    def is_active(
        self,
        now: datetime,
        *,
        tenant_id: str | None = None,
        workflow_id: str | None = None,
    ) -> bool:
        """Return whether the delegation rule is active at ``now`` and scope."""

        timestamp = ensure_utc(now, field_name="now")
        if not self.enabled or not _scope_matches(
            self.tenant_id,
            self.workflow_id,
            tenant_id,
            workflow_id,
        ):
            return False
        if self.starts_at is not None and timestamp < self.starts_at:
            return False
        if self.ends_at is not None and timestamp >= self.ends_at:
            return False
        return True


@dataclass(frozen=True, slots=True)
class OutOfOffice:
    """Out-of-office window routing an approver to a delegate."""

    user_id: str
    delegate: str
    starts_at: datetime
    ends_at: datetime
    tenant_id: str | None = None
    workflow_id: str | None = None

    def __post_init__(self) -> None:
        user_id = validate_identifier(self.user_id, field_name="out_of_office.user_id")
        delegate = validate_identifier(self.delegate, field_name="out_of_office.delegate")
        if user_id == delegate:
            raise EscalationValidationError("out_of_office delegate must differ from user_id")
        object.__setattr__(self, "user_id", user_id)
        object.__setattr__(self, "delegate", delegate)
        starts_at, ends_at = _validate_optional_window(
            self.starts_at,
            self.ends_at,
            prefix="out_of_office",
        )
        if starts_at is None or ends_at is None:
            raise EscalationValidationError(
                "out_of_office requires both starts_at and ends_at"
            )
        object.__setattr__(self, "starts_at", starts_at)
        object.__setattr__(self, "ends_at", ends_at)
        object.__setattr__(
            self,
            "tenant_id",
            _normalize_optional_scope(self.tenant_id, field_name="out_of_office.tenant_id"),
        )
        object.__setattr__(
            self,
            "workflow_id",
            _normalize_optional_scope(self.workflow_id, field_name="out_of_office.workflow_id"),
        )

    def is_active(
        self,
        now: datetime,
        *,
        tenant_id: str | None = None,
        workflow_id: str | None = None,
    ) -> bool:
        """Return whether this out-of-office window covers ``now`` and scope."""

        timestamp = ensure_utc(now, field_name="now")
        return (
            _scope_matches(self.tenant_id, self.workflow_id, tenant_id, workflow_id)
            and self.starts_at <= timestamp < self.ends_at
        )


OutOfOfficeWindow = OutOfOffice


class DelegationResolver:
    """Thread-safe resolver for delegation chains and out-of-office windows."""

    def __init__(
        self,
        rules: Iterable[Delegate] = (),
        *,
        delegates: Iterable[Delegate] | None = None,
        out_of_office: Iterable[OutOfOffice] = (),
        ooo: Iterable[OutOfOffice] | None = None,
        clock: ApprovalClock | None = None,
    ) -> None:
        if clock is not None and not callable(clock) and not callable(getattr(clock, "now", None)):
            raise TypeError("clock must be callable or expose now()")
        self._clock = clock
        self._lock = RLock()
        self._rules: list[Delegate] = []
        self._out_of_office: list[OutOfOffice] = []
        self._append_rules(rules)
        if delegates is not None:
            self._append_rules(delegates)
        self._append_out_of_office(out_of_office)
        if ooo is not None:
            self._append_out_of_office(ooo)

    def _append_rules(self, rules: Iterable[Delegate]) -> None:
        if isinstance(rules, (str, bytes, bytearray)) or not isinstance(rules, Iterable):
            raise TypeError("rules must be an iterable of Delegate objects")
        for rule in rules:
            if not isinstance(rule, Delegate):
                raise TypeError("rules must contain only Delegate objects")
            self._rules.append(rule)

    def _append_out_of_office(self, windows: Iterable[OutOfOffice]) -> None:
        if isinstance(windows, (str, bytes, bytearray)) or not isinstance(windows, Iterable):
            raise TypeError("out_of_office must be an iterable of OutOfOffice objects")
        for window in windows:
            if not isinstance(window, OutOfOffice):
                raise TypeError("out_of_office must contain only OutOfOffice objects")
            self._out_of_office.append(window)

    def add_delegate(self, rule: Delegate) -> Delegate:
        """Append a delegation rule and return it."""

        if not isinstance(rule, Delegate):
            raise TypeError("rule must be a Delegate")
        with self._lock:
            self._rules.append(rule)
        return rule

    add_rule = add_delegate

    def add_out_of_office(self, window: OutOfOffice) -> OutOfOffice:
        """Append an out-of-office window and return it."""

        if not isinstance(window, OutOfOffice):
            raise TypeError("window must be an OutOfOffice")
        with self._lock:
            self._out_of_office.append(window)
        return window

    @property
    def rules(self) -> tuple[Delegate, ...]:
        """Return a snapshot of configured delegation rules."""

        with self._lock:
            return tuple(self._rules)

    @property
    def out_of_office_windows(self) -> tuple[OutOfOffice, ...]:
        """Return a snapshot of configured out-of-office windows."""

        with self._lock:
            return tuple(self._out_of_office)

    def _now(self, explicit: datetime | None) -> datetime:
        if explicit is not None:
            return ensure_utc(explicit, field_name="now")
        return _clock_value(self._clock)

    def _single_hop_locked(
        self,
        user_id: str,
        *,
        now: datetime,
        tenant_id: str | None,
        workflow_id: str | None,
    ) -> str | None:
        for window in reversed(self._out_of_office):
            if window.user_id == user_id and window.is_active(
                now,
                tenant_id=tenant_id,
                workflow_id=workflow_id,
            ):
                return window.delegate
        for rule in reversed(self._rules):
            if rule.delegator == user_id and rule.is_active(
                now,
                tenant_id=tenant_id,
                workflow_id=workflow_id,
            ):
                return rule.delegate
        return None

    def resolve(
        self,
        delegator: str,
        *,
        now: datetime | None = None,
        tenant_id: str | None = None,
        workflow_id: str | None = None,
    ) -> str | None:
        """Resolve one approver through active delegation and OOO chains.

        Returns ``None`` when no active rule applies, otherwise the final
        delegate. Cyclic chains terminate at the last distinct approver.
        """

        current = validate_identifier(delegator, field_name="delegator")
        timestamp = self._now(now)
        visited: set[str] = {current}
        delegated = False
        with self._lock:
            while True:
                next_user = self._single_hop_locked(
                    current,
                    now=timestamp,
                    tenant_id=tenant_id,
                    workflow_id=workflow_id,
                )
                if next_user is None:
                    return current if delegated else None
                delegated = True
                if next_user in visited:
                    return current
                visited.add(next_user)
                current = next_user

    def resolve_approvers(
        self,
        approvers: Iterable[str],
        *,
        now: datetime | None = None,
        tenant_id: str | None = None,
        workflow_id: str | None = None,
    ) -> tuple[str, ...]:
        """Resolve effective approvers, preserving order and removing duplicates."""

        if isinstance(approvers, (str, bytes, bytearray)) or not isinstance(approvers, Iterable):
            raise EscalationValidationError("approvers must be an iterable of identifiers")
        timestamp = self._now(now)
        effective: list[str] = []
        seen: set[str] = set()
        for approver in approvers:
            original = validate_identifier(approver, field_name="approvers")
            resolved = self.resolve(
                original,
                now=timestamp,
                tenant_id=tenant_id,
                workflow_id=workflow_id,
            )
            effective_id = resolved if resolved is not None else original
            if effective_id not in seen:
                seen.add(effective_id)
                effective.append(effective_id)
        return tuple(effective)

    effective_approvers = resolve_approvers

    def is_out_of_office(
        self,
        user_id: str,
        *,
        now: datetime | None = None,
        tenant_id: str | None = None,
        workflow_id: str | None = None,
    ) -> bool:
        """Return whether a user has an active out-of-office window."""

        validated_user = validate_identifier(user_id, field_name="user_id")
        timestamp = self._now(now)
        with self._lock:
            return any(
                window.user_id == validated_user
                and window.is_active(
                    timestamp,
                    tenant_id=tenant_id,
                    workflow_id=workflow_id,
                )
                for window in self._out_of_office
            )

    def is_available(
        self,
        user_id: str,
        *,
        now: datetime | None = None,
        tenant_id: str | None = None,
        workflow_id: str | None = None,
    ) -> bool:
        """Return the inverse of :meth:`is_out_of_office`."""

        return not self.is_out_of_office(
            user_id,
            now=now,
            tenant_id=tenant_id,
            workflow_id=workflow_id,
        )


ActionType = EscalationActionType
EscalationActionKind = EscalationActionType
DelegateRule = Delegate
ExpiryBehavior = ExpiryAction


__all__ = [
    "DEFAULT_ESCALATE_AFTER",
    "DEFAULT_MAX_REMINDERS",
    "DEFAULT_MAX_REMINDER_INTERVAL",
    "DEFAULT_REMIND_AFTER",
    "MAX_ESCALATIONS",
    "ActionType",
    "Delegate",
    "DelegateRule",
    "DelegationResolver",
    "EscalationAction",
    "EscalationActionKind",
    "EscalationActionType",
    "EscalationEngine",
    "EscalationPolicy",
    "ExpiryAction",
    "ExpiryBehavior",
    "OutOfOffice",
    "OutOfOfficeWindow",
]
