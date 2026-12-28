"""Thread-safe usage recording, window aggregation, quotas, and reports."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from threading import RLock
from typing import Any, Protocol, runtime_checkable

from .errors import (
    MeteringError,
    MeteringStoreError,
    MeteringValidationError,
    QuotaExceededError,
    UsageEventConflictError,
)
from .models import (
    DEFAULT_SLIDING_WINDOW_SECONDS,
    AtomicRecordResult,
    DailyUsageRow,
    KeyUsageRow,
    MeteringDecision,
    QuotaCheckResult,
    QuotaDefinition,
    QuotaEvaluation,
    QuotaUsage,
    QuotaWarning,
    UsageAggregate,
    UsageEvent,
    UsageMetric,
    UsageReport,
    WindowBounds,
    WindowType,
    WindowUsage,
    coerce_metric,
    coerce_window,
    ensure_utc,
    utc_now,
    validate_identifier,
    validate_non_negative_int,
    validate_optional_identifier,
    validate_positive_int,
)


class MeteringClock(Protocol):
    """Port returning the current timezone-aware timestamp."""

    def __call__(self) -> datetime:
        """Return the current timestamp."""


QuotaEventLoader = Callable[
    [WindowBounds, str | None, str | None],
    tuple[UsageEvent, ...],
]
QuotaEvaluator = Callable[[QuotaEventLoader, UsageEvent], QuotaEvaluation]


@runtime_checkable
class UsageStore(Protocol):
    """Storage port for immutable usage events.

    ``check_and_append`` must execute duplicate detection, the quota evaluator,
    and the append as one atomic operation (for example under a row lock or a
    serializable transaction in an external database adapter).
    """

    def record(self, event: UsageEvent) -> tuple[UsageEvent, bool]:
        """Idempotently store *event* and return ``(event, created)``."""

    def check_and_append(
        self,
        event: UsageEvent,
        evaluator: QuotaEvaluator,
    ) -> AtomicRecordResult:
        """Atomically evaluate quotas and append *event* when allowed."""

    def query_events(
        self,
        start: datetime,
        end: datetime,
        *,
        principal_id: str | None = None,
        api_key_id: str | None = None,
        start_inclusive: bool = True,
        end_inclusive: bool = False,
    ) -> tuple[UsageEvent, ...]:
        """Return matching events ordered by ``(occurred_at, event_id)``."""


def resolve_window_bounds(
    window: WindowType | str,
    *,
    now: datetime,
    window_seconds: int | None = None,
) -> WindowBounds:
    """Resolve a quota window relative to *now* in UTC.

    Sliding windows are ``[now - window_seconds, now]``. Daily and monthly
    windows cover the current UTC calendar period up to *now*, both inclusive,
    so usage from an earlier day or month is excluded at the exact boundary.
    """

    normalized_window = coerce_window(window)
    normalized_now = ensure_utc(now, field_name="now")
    if normalized_window is WindowType.SLIDING:
        seconds = (
            DEFAULT_SLIDING_WINDOW_SECONDS
            if window_seconds is None
            else validate_positive_int(
                window_seconds,
                field_name="window_seconds",
            )
        )
        return WindowBounds(
            window=normalized_window,
            start=normalized_now - timedelta(seconds=seconds),
            end=normalized_now,
            start_inclusive=False,
            end_inclusive=True,
        )
    if window_seconds is not None:
        raise MeteringValidationError(
            "window_seconds is only valid for sliding windows",
            details={"field": "window_seconds", "window": normalized_window.value},
        )
    if normalized_window is WindowType.DAILY:
        start = normalized_now.replace(hour=0, minute=0, second=0, microsecond=0)
    else:
        start = normalized_now.replace(
            day=1,
            hour=0,
            minute=0,
            second=0,
            microsecond=0,
        )
    return WindowBounds(
        window=normalized_window,
        start=start,
        end=normalized_now,
        start_inclusive=True,
        end_inclusive=True,
    )


def _validate_quota_window_seconds(
    quota: QuotaDefinition,
) -> int | None:
    if quota.window is not WindowType.SLIDING:
        return None
    return (
        DEFAULT_SLIDING_WINDOW_SECONDS
        if quota.window_seconds is None
        else quota.window_seconds
    )


def _resolve_quota_bounds(
    quota: QuotaDefinition,
    *,
    now: datetime,
) -> WindowBounds:
    return resolve_window_bounds(
        quota.window,
        now=now,
        window_seconds=_validate_quota_window_seconds(quota),
    )


class InMemoryUsageStore:
    """Thread-safe in-memory :class:`UsageStore` implementation."""

    def __init__(self, events: Iterable[UsageEvent] = ()) -> None:
        self._lock = RLock()
        self._events: dict[str, UsageEvent] = {}
        for event in events:
            self.record(event)

    def __len__(self) -> int:
        with self._lock:
            return len(self._events)

    @property
    def events(self) -> tuple[UsageEvent, ...]:
        """Return an immutable, chronologically sorted event snapshot."""

        with self._lock:
            return self._sorted_events()

    def _sorted_events(self) -> tuple[UsageEvent, ...]:
        return tuple(
            sorted(self._events.values(), key=lambda event: (event.occurred_at, event.event_id))
        )

    def record(self, event: UsageEvent) -> tuple[UsageEvent, bool]:
        if not isinstance(event, UsageEvent):
            raise MeteringValidationError(
                "event must be a UsageEvent",
                details={"field": "event", "value_type": type(event).__name__},
            )
        with self._lock:
            existing = self._events.get(event.event_id)
            if existing is not None:
                if existing != event:
                    raise UsageEventConflictError(event.event_id)
                return existing, False
            self._events[event.event_id] = event
            return event, True

    def check_and_append(
        self,
        event: UsageEvent,
        evaluator: QuotaEvaluator,
    ) -> AtomicRecordResult:
        if not isinstance(event, UsageEvent):
            raise MeteringValidationError(
                "event must be a UsageEvent",
                details={"field": "event", "value_type": type(event).__name__},
            )
        if not callable(evaluator):
            raise MeteringValidationError(
                "evaluator must be callable",
                details={"field": "evaluator", "value_type": type(evaluator).__name__},
            )
        with self._lock:
            existing = self._events.get(event.event_id)
            if existing is not None:
                if existing != event:
                    raise UsageEventConflictError(event.event_id)
                return AtomicRecordResult(
                    recorded=False,
                    duplicate=True,
                    existing_event=existing,
                )
            loader: QuotaEventLoader = lambda bounds, principal, key: self._select(
                bounds.start,
                bounds.end,
                principal_id=principal,
                api_key_id=key,
                start_inclusive=bounds.start_inclusive,
                end_inclusive=bounds.end_inclusive,
                bounds=bounds,
            )
            evaluation = evaluator(loader, event)
            if not isinstance(evaluation, QuotaEvaluation):
                raise MeteringStoreError("check_and_append")
            if not evaluation.allowed:
                return AtomicRecordResult(
                    recorded=False,
                    duplicate=False,
                    evaluation=evaluation,
                )
            self._events[event.event_id] = event
            return AtomicRecordResult(
                recorded=True,
                duplicate=False,
                evaluation=evaluation,
                existing_event=event,
            )

    def query_events(
        self,
        start: datetime,
        end: datetime,
        *,
        principal_id: str | None = None,
        api_key_id: str | None = None,
        start_inclusive: bool = True,
        end_inclusive: bool = False,
    ) -> tuple[UsageEvent, ...]:
        with self._lock:
            return self._select(
                start,
                end,
                principal_id=principal_id,
                api_key_id=api_key_id,
                start_inclusive=start_inclusive,
                end_inclusive=end_inclusive,
            )

    def _select(
        self,
        start: datetime,
        end: datetime,
        *,
        principal_id: str | None,
        api_key_id: str | None,
        start_inclusive: bool,
        end_inclusive: bool,
        bounds: WindowBounds | None = None,
    ) -> tuple[UsageEvent, ...]:
        normalized_start = ensure_utc(start, field_name="start")
        normalized_end = ensure_utc(end, field_name="end")
        if normalized_start > normalized_end:
            raise MeteringValidationError(
                "query start must not be later than end",
                details={"field": "start"},
            )
        if bounds is None:
            bounds = WindowBounds(
                window=WindowType.SLIDING,
                start=normalized_start,
                end=normalized_end,
                start_inclusive=start_inclusive,
                end_inclusive=end_inclusive,
            )
        selected = []
        for event in self._events.values():
            if not bounds.contains(event.occurred_at):
                continue
            if principal_id is not None and event.principal_id != principal_id:
                continue
            if api_key_id is not None and event.api_key_id != api_key_id:
                continue
            selected.append(event)
        return tuple(
            sorted(selected, key=lambda event: (event.occurred_at, event.event_id))
        )


class MeteringService:
    """Application service for usage recording, quota enforcement, and reports."""

    def __init__(
        self,
        store: UsageStore | None = None,
        *,
        clock: MeteringClock | None = None,
        quotas: Iterable[QuotaDefinition] = (),
    ) -> None:
        self._store: UsageStore = InMemoryUsageStore() if store is None else store
        self._validate_store(self._store)
        if clock is not None and not callable(clock):
            raise MeteringValidationError(
                "clock must be callable or None",
                details={"field": "clock", "value_type": type(clock).__name__},
            )
        self._clock: MeteringClock = utc_now if clock is None else clock
        self._quotas_lock = RLock()
        self._quotas: dict[str, QuotaDefinition] = {}
        for quota in quotas:
            self.set_quota(quota)

    @staticmethod
    def _validate_store(store: object) -> None:
        required = ("record", "check_and_append", "query_events")
        for method_name in required:
            if not callable(getattr(store, method_name, None)):
                raise MeteringValidationError(
                    f"store must provide {method_name}()",
                    details={"field": "store", "method": method_name},
                )

    @property
    def store(self) -> UsageStore:
        """Return the injected usage store."""

        return self._store

    def _now(self) -> datetime:
        return ensure_utc(self._clock(), field_name="clock()")

    def _call_store(
        self,
        operation: str,
        function: Callable[..., Any],
        /,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        try:
            return function(*args, **kwargs)
        except MeteringError:
            raise
        except Exception as exc:
            raise MeteringStoreError(operation) from exc

    def _quota_snapshot(self) -> tuple[QuotaDefinition, ...]:
        with self._quotas_lock:
            return tuple(self._quotas.values())

    def set_quota(self, quota: QuotaDefinition) -> None:
        """Create or replace a quota definition by ``quota_id``."""

        if not isinstance(quota, QuotaDefinition):
            raise MeteringValidationError(
                "quota must be a QuotaDefinition",
                details={"field": "quota", "value_type": type(quota).__name__},
            )
        with self._quotas_lock:
            self._quotas[quota.quota_id] = quota

    def remove_quota(self, quota_id: str) -> bool:
        """Remove a quota and return whether it existed."""

        normalized = validate_identifier(quota_id, field_name="quota_id")
        with self._quotas_lock:
            return self._quotas.pop(normalized, None) is not None

    def get_quota(self, quota_id: str) -> QuotaDefinition | None:
        """Return a quota definition when present."""

        normalized = validate_identifier(quota_id, field_name="quota_id")
        with self._quotas_lock:
            return self._quotas.get(normalized)

    def list_quotas(self) -> tuple[QuotaDefinition, ...]:
        """Return all quota definitions ordered by ``quota_id``."""

        with self._quotas_lock:
            return tuple(
                sorted(self._quotas.values(), key=lambda quota: quota.quota_id)
            )

    def _build_event(
        self,
        *,
        principal_id: str,
        api_key_id: str | None,
        requests: int,
        runs: int,
        node_executions: int,
        occurred_at: datetime | None,
        event_id: str | None,
        metadata: Mapping[str, Any] | None,
    ) -> UsageEvent:
        timestamp = self._now() if occurred_at is None else occurred_at
        resolved_event_id = (
            f"evt_{uuid.uuid4().hex}"
            if event_id is None
            else validate_identifier(event_id, field_name="event_id")
        )
        return UsageEvent(
            event_id=resolved_event_id,
            principal_id=principal_id,
            api_key_id=api_key_id,
            occurred_at=timestamp,
            requests=requests,
            runs=runs,
            node_executions=node_executions,
            metadata={} if metadata is None else metadata,
        )

    def record_usage(
        self,
        *,
        principal_id: str,
        api_key_id: str | None = None,
        requests: int = 0,
        runs: int = 0,
        node_executions: int = 0,
        occurred_at: datetime | None = None,
        event_id: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> UsageEvent:
        """Record usage without enforcing quotas.

        Use :meth:`check_and_record` when the increment must be rejected before
        it is persisted under a hard quota. Reusing ``event_id`` with identical
        data is idempotent; reusing it with different data raises
        :class:`UsageEventConflictError`.
        """

        event = self._build_event(
            principal_id=principal_id,
            api_key_id=api_key_id,
            requests=requests,
            runs=runs,
            node_executions=node_executions,
            occurred_at=occurred_at,
            event_id=event_id,
            metadata=metadata,
        )
        result = self._call_store("record", self._store.record, event)
        if not isinstance(result, tuple) or len(result) != 2:
            raise MeteringStoreError("record")
        stored, _created = result
        if not isinstance(stored, UsageEvent):
            raise MeteringStoreError("record")
        return stored

    def _evaluate_quotas(
        self,
        loader: QuotaEventLoader,
        event: UsageEvent,
        quotas: tuple[QuotaDefinition, ...],
    ) -> QuotaEvaluation:
        applicable = [
            quota
            for quota in quotas
            if quota.applies_to(event.principal_id, event.api_key_id)
            and event.count_for(quota.metric) > 0
        ]
        applicable.sort(
            key=lambda quota: (
                quota.principal_id is None,
                quota.api_key_id is None,
                quota.quota_id,
            )
        )
        usages: list[QuotaUsage] = []
        warnings: list[QuotaWarning] = []
        violations: list[QuotaUsage] = []
        for quota in applicable:
            bounds = _resolve_quota_bounds(quota, now=event.occurred_at)
            events = loader(bounds, quota.principal_id, quota.api_key_id)
            if not isinstance(events, tuple):
                events = tuple(events)
            current = sum(item.count_for(quota.metric) for item in events)
            delta = event.count_for(quota.metric)
            projected = current + delta
            status = QuotaUsage(
                quota_id=quota.quota_id,
                metric=quota.metric,
                window=quota.window,
                limit=quota.limit,
                soft_limit=quota.soft_limit,
                hard_limit=quota.hard_limit,
                used=projected,
            )
            usages.append(status)
            threshold = status.warning_threshold
            if threshold is not None and projected >= threshold:
                warnings.append(
                    QuotaWarning(
                        quota_id=quota.quota_id,
                        metric=quota.metric,
                        window=quota.window,
                        limit=quota.limit,
                        threshold=threshold,
                        used=current,
                        projected=projected,
                        hard_limit=quota.hard_limit,
                    )
                )
            if quota.hard_limit and projected > quota.limit:
                violations.append(status)
        return QuotaEvaluation(
            allowed=not violations,
            warnings=tuple(warnings),
            quotas=tuple(usages),
            violations=tuple(violations),
        )

    def check_quota(
        self,
        *,
        principal_id: str,
        api_key_id: str | None = None,
        requests: int = 0,
        runs: int = 0,
        node_executions: int = 0,
        occurred_at: datetime | None = None,
    ) -> QuotaCheckResult:
        """Check a prospective increment without recording it."""

        event = self._build_event(
            principal_id=principal_id,
            api_key_id=api_key_id,
            requests=requests,
            runs=runs,
            node_executions=node_executions,
            occurred_at=occurred_at,
            event_id=None,
            metadata=None,
        )

        def loader(
            bounds: WindowBounds,
            principal: str | None,
            key: str | None,
        ) -> tuple[UsageEvent, ...]:
            result = self._call_store(
                "query_events",
                self._store.query_events,
                bounds.start,
                bounds.end,
                principal_id=principal,
                api_key_id=key,
                start_inclusive=bounds.start_inclusive,
                end_inclusive=bounds.end_inclusive,
            )
            return self._validate_events_result("query_events", result)

        evaluation = self._evaluate_quotas(
            loader,
            event,
            self._quota_snapshot(),
        )
        return QuotaCheckResult(
            allowed=evaluation.allowed,
            warnings=evaluation.warnings,
            quotas=evaluation.quotas,
            violations=evaluation.violations,
        )

    def check_and_record(
        self,
        *,
        principal_id: str,
        api_key_id: str | None = None,
        requests: int = 0,
        runs: int = 0,
        node_executions: int = 0,
        occurred_at: datetime | None = None,
        event_id: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> MeteringDecision:
        """Atomically check all applicable quotas and record the event.

        Raises :class:`QuotaExceededError` without recording when any hard quota
        would be exceeded. Soft quota crossings are returned as warnings.
        """

        event = self._build_event(
            principal_id=principal_id,
            api_key_id=api_key_id,
            requests=requests,
            runs=runs,
            node_executions=node_executions,
            occurred_at=occurred_at,
            event_id=event_id,
            metadata=metadata,
        )

        def evaluate(loader: QuotaEventLoader, candidate: UsageEvent) -> QuotaEvaluation:
            return self._evaluate_quotas(
                loader,
                candidate,
                self._quota_snapshot(),
            )

        result = self._call_store(
            "check_and_append",
            self._store.check_and_append,
            event,
            evaluate,
        )
        if not isinstance(result, AtomicRecordResult):
            raise MeteringStoreError("check_and_append")
        if result.duplicate:
            duplicate_event = result.existing_event or event
            return MeteringDecision(
                event=duplicate_event,
                recorded=False,
                duplicate=True,
                warnings=(),
                quotas=(),
            )
        evaluation = result.evaluation or QuotaEvaluation(allowed=True)
        if not evaluation.allowed or evaluation.violations:
            violation = evaluation.violations[0]
            delta = event.count_for(violation.metric)
            raise QuotaExceededError(
                quota_id=violation.quota_id,
                metric=violation.metric.value,
                window=violation.window.value,
                limit=violation.limit,
                current=violation.used - delta,
                requested=delta,
                projected=violation.used,
            )
        if not result.recorded:
            raise MeteringStoreError("check_and_append")
        return MeteringDecision(
            event=event,
            recorded=True,
            duplicate=False,
            warnings=evaluation.warnings,
            quotas=evaluation.quotas,
        )

    @staticmethod
    def _validate_events_result(
        operation: str,
        result: object,
    ) -> tuple[UsageEvent, ...]:
        if not isinstance(result, (tuple, list)):
            raise MeteringStoreError(operation)
        events = tuple(result)
        if not all(isinstance(event, UsageEvent) for event in events):
            raise MeteringStoreError(operation)
        return events

    def quota_status(
        self,
        *,
        principal_id: str | None = None,
        api_key_id: str | None = None,
        at: datetime | None = None,
    ) -> tuple[QuotaUsage, ...]:
        """Return current usage for all quotas applicable to an attribution."""

        normalized_principal = validate_optional_identifier(
            principal_id,
            field_name="principal_id",
        )
        normalized_key = validate_optional_identifier(api_key_id, field_name="api_key_id")
        now = self._now() if at is None else ensure_utc(at, field_name="at")
        quotas = self._quota_snapshot()
        statuses: list[QuotaUsage] = []
        for quota in sorted(quotas, key=lambda item: item.quota_id):
            if quota.principal_id is not None and quota.principal_id != normalized_principal:
                continue
            if quota.api_key_id is not None and quota.api_key_id != normalized_key:
                continue
            if not quota.enabled:
                continue
            bounds = _resolve_quota_bounds(quota, now=now)
            events = self._call_store(
                "query_events",
                self._store.query_events,
                bounds.start,
                bounds.end,
                principal_id=quota.principal_id,
                api_key_id=quota.api_key_id,
                start_inclusive=bounds.start_inclusive,
                end_inclusive=bounds.end_inclusive,
            )
            normalized_events = self._validate_events_result("query_events", events)
            used = sum(item.count_for(quota.metric) for item in normalized_events)
            statuses.append(
                QuotaUsage(
                    quota_id=quota.quota_id,
                    metric=quota.metric,
                    window=quota.window,
                    limit=quota.limit,
                    soft_limit=quota.soft_limit,
                    hard_limit=quota.hard_limit,
                    used=used,
                )
            )
        return tuple(statuses)

    def usage_for_window(
        self,
        window: WindowType | str,
        *,
        now: datetime | None = None,
        window_seconds: int | None = None,
        principal_id: str | None = None,
        api_key_id: str | None = None,
    ) -> WindowUsage:
        """Aggregate usage over a sliding, natural-day, or natural-month window."""

        normalized_principal = validate_optional_identifier(
            principal_id,
            field_name="principal_id",
        )
        normalized_key = validate_optional_identifier(api_key_id, field_name="api_key_id")
        effective_now = self._now() if now is None else ensure_utc(now, field_name="now")
        bounds = resolve_window_bounds(
            window,
            now=effective_now,
            window_seconds=window_seconds,
        )
        events = self._call_store(
            "query_events",
            self._store.query_events,
            bounds.start,
            bounds.end,
            principal_id=normalized_principal,
            api_key_id=normalized_key,
            start_inclusive=bounds.start_inclusive,
            end_inclusive=bounds.end_inclusive,
        )
        normalized_events = self._validate_events_result("query_events", events)
        return WindowUsage(
            window=bounds.window,
            start=bounds.start,
            end=bounds.end,
            usage=UsageAggregate.from_events(normalized_events),
        )

    def report(
        self,
        start: datetime,
        end: datetime,
        *,
        principal_id: str | None = None,
        api_key_id: str | None = None,
    ) -> UsageReport:
        """Build daily and per-key usage summaries for ``[start, end)``."""

        normalized_start = ensure_utc(start, field_name="start")
        normalized_end = ensure_utc(end, field_name="end")
        if normalized_start >= normalized_end:
            raise MeteringValidationError(
                "report start must be earlier than end",
                details={"field": "start"},
            )
        normalized_principal = validate_optional_identifier(
            principal_id,
            field_name="principal_id",
        )
        normalized_key = validate_optional_identifier(api_key_id, field_name="api_key_id")
        result = self._call_store(
            "query_events",
            self._store.query_events,
            normalized_start,
            normalized_end,
            principal_id=normalized_principal,
            api_key_id=normalized_key,
            start_inclusive=True,
            end_inclusive=False,
        )
        events = self._validate_events_result("query_events", result)
        daily: dict[date, UsageAggregate] = {}
        per_key: dict[tuple[str, str | None], UsageAggregate] = {}
        for event in events:
            day = event.occurred_at.astimezone(timezone.utc).date()
            daily[day] = daily.get(day, UsageAggregate()) + UsageAggregate.from_events((event,))
            key = (event.principal_id, event.api_key_id)
            per_key[key] = per_key.get(key, UsageAggregate()) + UsageAggregate.from_events((event,))
        by_day = tuple(
            DailyUsageRow(day=day, usage=usage)
            for day, usage in sorted(daily.items(), key=lambda item: item[0])
        )
        by_key = tuple(
            KeyUsageRow(principal_id=principal, api_key_id=key, usage=usage)
            for (principal, key), usage in sorted(
                per_key.items(),
                key=lambda item: (item[0][0], item[0][1] is not None, item[0][1] or ""),
            )
        )
        return UsageReport(
            start=normalized_start,
            end=normalized_end,
            principal_id=normalized_principal,
            api_key_id=normalized_key,
            total=UsageAggregate.from_events(events),
            by_day=by_day,
            by_key=by_key,
        )

    def record_run(
        self,
        *,
        principal_id: str,
        api_key_id: str | None = None,
        node_executions: int = 0,
        occurred_at: datetime | None = None,
        event_id: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        enforce_quotas: bool = True,
    ) -> MeteringDecision | UsageEvent:
        """Convenience hook recording one run plus its node executions."""

        if enforce_quotas:
            return self.check_and_record(
                principal_id=principal_id,
                api_key_id=api_key_id,
                runs=1,
                node_executions=node_executions,
                occurred_at=occurred_at,
                event_id=event_id,
                metadata=metadata,
            )
        return self.record_usage(
            principal_id=principal_id,
            api_key_id=api_key_id,
            runs=1,
            node_executions=node_executions,
            occurred_at=occurred_at,
            event_id=event_id,
            metadata=metadata,
        )
