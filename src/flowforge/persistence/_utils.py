"""Internal helpers shared by persistence adapters."""

from __future__ import annotations

import copy
import math
import uuid
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from typing import Any

from ..domain.enums import RunStatus
from ..domain.errors import ValidationError
from ..domain.models import WorkflowDefinition
from ..engine.models import WorkflowRun
from .models import OutboxEvent, ensure_utc


def validate_pagination(limit: object, offset: object) -> tuple[int, int]:
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise ValidationError(
            "limit must be a positive integer",
            details={"field": "limit", "value": limit if isinstance(limit, int) else repr(limit)},
        )
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ValidationError(
            "offset must be a non-negative integer",
            details={"field": "offset", "value": offset if isinstance(offset, int) else repr(offset)},
        )
    return limit, offset


def validate_expected_version(expected_version: object) -> int | None:
    if expected_version is None:
        return None
    if (
        isinstance(expected_version, bool)
        or not isinstance(expected_version, int)
        or expected_version < 0
    ):
        raise ValidationError(
            "expected_version must be a non-negative integer or None",
            details={"field": "expected_version", "value": repr(expected_version)},
        )
    return expected_version


def normalize_status(status: RunStatus | str | None) -> RunStatus | None:
    if status is None:
        return None
    try:
        return RunStatus(status)
    except (TypeError, ValueError) as exc:
        raise ValidationError(
            "Unknown run status filter",
            details={"field": "status", "value": str(status)},
        ) from exc


def normalize_time_filter(value: datetime | None, *, field_name: str) -> datetime | None:
    if value is None:
        return None
    return ensure_utc(value, field_name=field_name)


def clone_workflow(workflow: WorkflowDefinition) -> WorkflowDefinition:
    if not isinstance(workflow, WorkflowDefinition):
        raise ValidationError(
            "workflow must be a WorkflowDefinition instance",
            details={"value_type": type(workflow).__name__},
        )
    return WorkflowDefinition.from_dict(copy.deepcopy(workflow.to_dict()))


def clone_run(run: WorkflowRun) -> WorkflowRun:
    if not isinstance(run, WorkflowRun):
        raise ValidationError(
            "run must be a WorkflowRun instance",
            details={"value_type": type(run).__name__},
        )
    return WorkflowRun.from_dict(copy.deepcopy(run.to_dict()))


def clone_event(event: OutboxEvent) -> OutboxEvent:
    return OutboxEvent.from_dict(copy.deepcopy(event.to_dict()))


def build_outbox_event(
    event: OutboxEvent | str | None = None,
    event_type: str | None = None,
    payload: Mapping[str, Any] | None = None,
    *,
    aggregate: str | None = None,
    event_id: str | None = None,
    created_at: datetime | None = None,
    next_attempt_at: datetime | None = None,
) -> OutboxEvent:
    if isinstance(event, OutboxEvent):
        if any(
            value is not None
            for value in (
                event_type,
                payload,
                aggregate,
                event_id,
                created_at,
                next_attempt_at,
            )
        ):
            raise ValidationError(
                "enqueue(event) does not accept additional event fields",
                details={"field": "event"},
            )
        return clone_event(event)
    if isinstance(event, str):
        if aggregate is not None:
            raise ValidationError(
                "aggregate was provided both positionally and by keyword",
                details={"field": "aggregate"},
            )
        aggregate = event
    elif event is not None:
        raise ValidationError(
            "enqueue expects an OutboxEvent, aggregate name, or keyword arguments",
            details={"value_type": type(event).__name__},
        )
    if aggregate is None or event_type is None:
        raise ValidationError(
            "enqueue requires aggregate and event_type",
            details={"fields": ["aggregate", "event_type"]},
        )
    if payload is not None and not isinstance(payload, Mapping):
        raise ValidationError(
            "outbox payload must be a mapping",
            details={"field": "payload", "value_type": type(payload).__name__},
        )
    return OutboxEvent(
        id=event_id or uuid.uuid4().hex,
        aggregate=aggregate,
        event_type=event_type,
        payload={} if payload is None else payload,
        created_at=datetime.now(timezone.utc) if created_at is None else created_at,
        next_attempt_at=next_attempt_at,
    )


def run_matches_filters(
    run: WorkflowRun,
    *,
    workflow_id: str | None,
    status: RunStatus | None,
    started_after: datetime | None,
    started_before: datetime | None,
    finished_after: datetime | None,
    finished_before: datetime | None,
) -> bool:
    if workflow_id is not None and run.workflow_id != workflow_id:
        return False
    if status is not None and run.status != status:
        return False

    def in_range(
        value: datetime | None,
        after: datetime | None,
        before: datetime | None,
    ) -> bool:
        if after is None and before is None:
            return True
        if value is None:
            return False
        normalized = ensure_utc(value, field_name="run timestamp")
        if after is not None and normalized < after:
            return False
        if before is not None and normalized > before:
            return False
        return True

    return in_range(run.started_at, started_after, started_before) and in_range(
        run.finished_at,
        finished_after,
        finished_before,
    )


def run_sort_key(run: WorkflowRun) -> tuple[datetime, str]:
    timestamp = (
        ensure_utc(run.started_at, field_name="started_at")
        if run.started_at is not None
        else datetime.min.replace(tzinfo=timezone.utc)
    )
    return timestamp, run.run_id


def validate_seconds(value: object, *, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValidationError(
            f"{field_name} must be a non-negative finite number",
            details={"field": field_name, "value": repr(value)},
        )
    result = float(value)
    if not math.isfinite(result) or result < 0:
        raise ValidationError(
            f"{field_name} must be a non-negative finite number",
            details={"field": field_name, "value": repr(value)},
        )
    return result


def failure_backoff(
    attempts: int,
    *,
    base_delay: float,
    max_delay: float,
) -> float:
    exponent = min(max(0, attempts - 1), 30)
    return min(max_delay, base_delay * (2**exponent))


def lease_until(now: datetime, seconds: float) -> datetime:
    return now + timedelta(seconds=seconds)
