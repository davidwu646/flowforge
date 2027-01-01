"""Form task lifecycle, SLA tracking, delegation, and transition history."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from .errors import (
    AssignmentConflictError,
    AssignmentValidationError,
    SubmissionImmutableError,
    SubmissionStateError,
)
from .schema import FormSchema
from .validation import validate_submission

DEFAULT_ESCALATION_THRESHOLD = timedelta(hours=24)
DEFAULT_AT_RISK_RATIO = 0.8
MAX_NOTE_LENGTH = 2_000

_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@-]{0,127}$")
_CLOSED_STATUSES = frozenset({"approved", "rejected", "expired", "cancelled"})


class FormTaskStatus(StrEnum):
    """Lifecycle states for a human-task form assignment."""

    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    SUBMITTED = "submitted"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


TaskStatus = FormTaskStatus


class SlaStatus(StrEnum):
    """Derived SLA health for an open task."""

    ON_TRACK = "on_track"
    AT_RISK = "at_risk"
    OVERDUE = "overdue"


class AssigneeType(StrEnum):
    """Whether a task is assigned to one user or a group queue."""

    USER = "user"
    GROUP = "group"


class TaskAction(StrEnum):
    """Auditable lifecycle actions recorded in task history."""

    CREATED = "created"
    CLAIMED = "claimed"
    DRAFT_SAVED = "draft_saved"
    SUBMITTED = "submitted"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"
    CANCELLED = "cancelled"
    DELEGATED = "delegated"
    ESCALATED = "escalated"


def utc_now() -> datetime:
    """Return the current timezone-aware UTC timestamp."""

    return datetime.now(timezone.utc)


def ensure_utc(value: object, *, field_name: str = "timestamp") -> datetime:
    """Validate a datetime and normalize it to UTC."""

    if not isinstance(value, datetime):
        raise AssignmentValidationError(f"{field_name} must be a datetime")
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    try:
        return value.astimezone(timezone.utc)
    except (OverflowError, ValueError) as exc:
        raise AssignmentValidationError(f"{field_name} has an invalid timezone offset") from exc


def _parse_utc(value: object, *, field_name: str) -> datetime:
    if not isinstance(value, str):
        raise AssignmentValidationError(f"{field_name} must be an ISO datetime string")
    text = value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise AssignmentValidationError(f"{field_name} must be an ISO datetime string") from exc
    return ensure_utc(parsed, field_name=field_name)


def _validate_identifier(value: object, *, field_name: str) -> str:
    if not isinstance(value, str) or not _IDENTIFIER_RE.fullmatch(value):
        raise AssignmentValidationError(
            f"{field_name} must be a non-empty identifier up to 128 characters"
        )
    return value


def _validate_note(value: object, *, field_name: str = "note") -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise AssignmentValidationError(f"{field_name} must be a string")
    if len(value) > MAX_NOTE_LENGTH:
        raise AssignmentValidationError(f"{field_name} exceeds {MAX_NOTE_LENGTH} characters")
    return value


def _coerce_status(value: object) -> FormTaskStatus:
    if isinstance(value, FormTaskStatus):
        return value
    if isinstance(value, str):
        try:
            return FormTaskStatus(value.strip().lower())
        except ValueError as exc:
            raise AssignmentValidationError(f"unsupported task status {value!r}") from exc
    raise AssignmentValidationError("task status must be a string or FormTaskStatus")


def _coerce_assignee_type(value: object) -> AssigneeType:
    if isinstance(value, AssigneeType):
        return value
    if isinstance(value, str):
        try:
            return AssigneeType(value.strip().lower())
        except ValueError as exc:
            raise AssignmentValidationError(
                f"unsupported assignee type {value!r}; use 'user' or 'group'"
            ) from exc
    raise AssignmentValidationError("assignee type must be a string or AssigneeType")


def _coerce_action(value: object) -> TaskAction:
    if isinstance(value, TaskAction):
        return value
    if isinstance(value, str):
        try:
            return TaskAction(value.strip().lower())
        except ValueError as exc:
            raise AssignmentValidationError(f"unsupported history action {value!r}") from exc
    raise AssignmentValidationError("history action must be a string or TaskAction")


def _serialize_value(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(key): _serialize_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_serialize_value(item) for item in value]
    return value


@dataclass(frozen=True, slots=True)
class TaskHistoryEntry:
    """One immutable task transition or audit event."""

    actor: str
    at: datetime
    action: TaskAction | str
    note: str | None = None
    from_status: FormTaskStatus | str | None = None
    to_status: FormTaskStatus | str | None = None

    def __post_init__(self) -> None:
        actor = self.actor
        if not isinstance(actor, str) or not actor.strip() or len(actor) > 128:
            raise AssignmentValidationError("history actor must be a non-empty string")
        object.__setattr__(self, "actor", actor.strip())
        object.__setattr__(self, "at", ensure_utc(self.at, field_name="history.at"))
        object.__setattr__(self, "action", _coerce_action(self.action))
        object.__setattr__(self, "note", _validate_note(self.note))
        if self.from_status is not None:
            object.__setattr__(self, "from_status", _coerce_status(self.from_status))
        if self.to_status is not None:
            object.__setattr__(self, "to_status", _coerce_status(self.to_status))

    def to_dict(self) -> dict[str, Any]:
        """Serialize the history entry."""

        return {
            "actor": self.actor,
            "at": self.at.isoformat(),
            "action": self.action.value,
            "note": self.note,
            "from_status": self.from_status.value if self.from_status else None,
            "to_status": self.to_status.value if self.to_status else None,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> TaskHistoryEntry:
        """Deserialize a history entry."""

        if not isinstance(raw, Mapping):
            raise AssignmentValidationError("history entry must be an object")
        required = {"actor", "at", "action"}
        if not required.issubset(raw):
            raise AssignmentValidationError("history entry is missing required keys")
        return cls(
            actor=raw["actor"],
            at=_parse_utc(raw["at"], field_name="history.at"),
            action=raw["action"],
            note=raw.get("note"),
            from_status=raw.get("from_status"),
            to_status=raw.get("to_status"),
        )


@dataclass(frozen=True, slots=True)
class FormTask:
    """Immutable human-task assignment pinned to one form schema version."""

    task_id: str
    schema: FormSchema
    assignee: str
    assignee_type: AssigneeType | str
    created_at: datetime
    updated_at: datetime
    status: FormTaskStatus | str = FormTaskStatus.PENDING
    values: Mapping[str, Any] = field(default_factory=dict)
    due_at: datetime | None = None
    submitted_at: datetime | None = None
    decided_at: datetime | None = None
    decision_comment: str | None = None
    escalation_threshold: timedelta = DEFAULT_ESCALATION_THRESHOLD
    at_risk_ratio: float = DEFAULT_AT_RISK_RATIO
    escalated: bool = False
    claimed_by: str | None = None
    delegated_from: str | None = None
    history: tuple[TaskHistoryEntry, ...] = ()
    version: int = 1

    def __post_init__(self) -> None:
        if not isinstance(self.schema, FormSchema):
            raise AssignmentValidationError("schema must be a FormSchema")
        task_id = _validate_identifier(self.task_id, field_name="task_id")
        object.__setattr__(self, "task_id", task_id)
        object.__setattr__(self, "assignee", _validate_identifier(self.assignee, field_name="assignee"))
        object.__setattr__(self, "assignee_type", _coerce_assignee_type(self.assignee_type))
        object.__setattr__(self, "status", _coerce_status(self.status))
        created_at = ensure_utc(self.created_at, field_name="created_at")
        updated_at = ensure_utc(self.updated_at, field_name="updated_at")
        object.__setattr__(self, "created_at", created_at)
        object.__setattr__(self, "updated_at", updated_at)
        if self.due_at is not None:
            due_at = ensure_utc(self.due_at, field_name="due_at")
            if due_at <= created_at:
                raise AssignmentValidationError("due_at must be after created_at")
            object.__setattr__(self, "due_at", due_at)
        for attr in ("submitted_at", "decided_at"):
            value = getattr(self, attr)
            if value is not None:
                object.__setattr__(self, attr, ensure_utc(value, field_name=attr))
        object.__setattr__(self, "decision_comment", _validate_note(self.decision_comment, field_name="decision_comment"))
        if not isinstance(self.escalation_threshold, timedelta) or self.escalation_threshold < timedelta(0):
            raise AssignmentValidationError("escalation_threshold must be a non-negative timedelta")
        if (
            isinstance(self.at_risk_ratio, bool)
            or not isinstance(self.at_risk_ratio, (int, float))
            or not 0.0 < float(self.at_risk_ratio) <= 1.0
        ):
            raise AssignmentValidationError("at_risk_ratio must be a number in (0, 1]")
        object.__setattr__(self, "at_risk_ratio", float(self.at_risk_ratio))
        if not isinstance(self.escalated, bool):
            raise AssignmentValidationError("escalated must be a boolean")
        if self.claimed_by is not None:
            object.__setattr__(self, "claimed_by", _validate_identifier(self.claimed_by, field_name="claimed_by"))
        if self.delegated_from is not None:
            object.__setattr__(self, "delegated_from", _validate_identifier(self.delegated_from, field_name="delegated_from"))
        if not isinstance(self.values, Mapping):
            raise AssignmentValidationError("values must be a mapping")
        object.__setattr__(self, "values", MappingProxyType(dict(self.values)))
        if isinstance(self.history, (str, bytes, bytearray)) or not isinstance(self.history, tuple):
            try:
                history = tuple(self.history)
            except TypeError as exc:
                raise AssignmentValidationError("history must be a sequence of entries") from exc
            if any(not isinstance(entry, TaskHistoryEntry) for entry in history):
                raise AssignmentValidationError("history must contain TaskHistoryEntry values")
            object.__setattr__(self, "history", history)
        elif any(not isinstance(entry, TaskHistoryEntry) for entry in self.history):
            raise AssignmentValidationError("history must contain TaskHistoryEntry values")
        if isinstance(self.version, bool) or not isinstance(self.version, int) or self.version < 1:
            raise AssignmentValidationError("version must be a positive integer")

    @property
    def schema_id(self) -> str:
        """Return the pinned schema identifier."""

        return self.schema.id

    @property
    def schema_version(self) -> int:
        """Return the pinned schema version."""

        return self.schema.version

    @property
    def submitted_values(self) -> Mapping[str, Any]:
        """Alias for the current immutable value snapshot."""

        return self.values

    @property
    def is_open(self) -> bool:
        """Return whether the task still accepts assignee work."""

        return self.status in (FormTaskStatus.PENDING, FormTaskStatus.IN_PROGRESS)

    @property
    def is_terminal(self) -> bool:
        """Return whether the task is closed."""

        return self.status.value in _CLOSED_STATUSES

    def sla_status(self, now: datetime | None = None) -> SlaStatus:
        """Compute SLA health from the task timeline and ``now``."""

        if self.due_at is None or self.is_terminal:
            return SlaStatus.ON_TRACK
        current = ensure_utc(now, field_name="now") if now is not None else utc_now()
        if current >= self.due_at:
            return SlaStatus.OVERDUE
        total = (self.due_at - self.created_at).total_seconds()
        if total <= 0:
            return SlaStatus.OVERDUE
        elapsed = (current - self.created_at).total_seconds()
        if elapsed >= total * self.at_risk_ratio:
            return SlaStatus.AT_RISK
        return SlaStatus.ON_TRACK

    def is_overdue(self, now: datetime | None = None) -> bool:
        """Return whether the task is past its due time."""

        return self.sla_status(now) is SlaStatus.OVERDUE

    def is_escalated(self, now: datetime | None = None) -> bool:
        """Return whether the task is overdue beyond its escalation threshold."""

        if self.due_at is None or self.is_terminal:
            return False
        current = ensure_utc(now, field_name="now") if now is not None else utc_now()
        return current >= self.due_at + self.escalation_threshold

    def with_escalation(self, now: datetime | None = None) -> FormTask:
        """Return a task with the escalation flag and history applied when due."""

        current = ensure_utc(now, field_name="now") if now is not None else utc_now()
        if self.escalated or not self.is_escalated(current):
            return self
        entry = TaskHistoryEntry(
            actor="system",
            at=current,
            action=TaskAction.ESCALATED,
            note="overdue beyond escalation threshold",
            from_status=self.status,
            to_status=self.status,
        )
        return replace(
            self,
            escalated=True,
            updated_at=current,
            history=(*self.history, entry),
            version=self.version + 1,
        )

    def _entry(
        self,
        actor: str,
        at: datetime,
        action: TaskAction,
        note: str | None,
        new_status: FormTaskStatus,
    ) -> TaskHistoryEntry:
        return TaskHistoryEntry(
            actor=actor,
            at=at,
            action=action,
            note=note,
            from_status=self.status,
            to_status=new_status,
        )

    def _require_open(self, operation: str, *, immutable: bool = False) -> None:
        if self.status in (FormTaskStatus.SUBMITTED, FormTaskStatus.APPROVED, FormTaskStatus.REJECTED):
            error_type = SubmissionImmutableError if immutable else SubmissionStateError
            raise error_type(self.task_id, state=self.status.value, operation=operation)
        if not self.is_open:
            raise SubmissionStateError(self.task_id, state=self.status.value, operation=operation)

    def _require_assignee_actor(self, actor: str, operation: str) -> str:
        normalized = _validate_identifier(actor, field_name="actor")
        if self.assignee_type is AssigneeType.USER and normalized != self.assignee:
            raise AssignmentConflictError(
                self.task_id,
                actor=normalized,
                reason=f"only assignee {self.assignee!r} may {operation}",
            )
        return normalized

    def claim(self, actor: str, *, at: datetime | None = None) -> FormTask:
        """Claim a group-assigned task for one user."""

        normalized = _validate_identifier(actor, field_name="actor")
        if self.status is not FormTaskStatus.PENDING:
            raise SubmissionStateError(self.task_id, state=self.status.value, operation="claim")
        if self.assignee_type is not AssigneeType.GROUP:
            raise AssignmentConflictError(
                self.task_id,
                actor=normalized,
                reason="task is already assigned to a user",
            )
        timestamp = ensure_utc(at, field_name="at") if at is not None else utc_now()
        previous = self.assignee
        entry = self._entry(
            normalized,
            timestamp,
            TaskAction.CLAIMED,
            f"claimed from group {previous}",
            FormTaskStatus.IN_PROGRESS,
        )
        return replace(
            self,
            assignee=normalized,
            assignee_type=AssigneeType.USER,
            claimed_by=normalized,
            status=FormTaskStatus.IN_PROGRESS,
            updated_at=timestamp,
            history=(*self.history, entry),
            version=self.version + 1,
        )

    def save_draft(
        self,
        values: Mapping[str, Any],
        actor: str,
        *,
        at: datetime | None = None,
    ) -> FormTask:
        """Validate a draft partially and persist it while the task is open."""

        self._require_open("save draft", immutable=True)
        normalized = self._require_assignee_actor(actor, "save a draft")
        cleaned = validate_submission(self.schema, values, partial=True)
        timestamp = ensure_utc(at, field_name="at") if at is not None else utc_now()
        entry = self._entry(
            normalized,
            timestamp,
            TaskAction.DRAFT_SAVED,
            None,
            FormTaskStatus.IN_PROGRESS,
        )
        return replace(
            self,
            status=FormTaskStatus.IN_PROGRESS,
            values=cleaned,
            updated_at=timestamp,
            history=(*self.history, entry),
            version=self.version + 1,
        )

    def submit(
        self,
        values: Mapping[str, Any],
        actor: str,
        *,
        at: datetime | None = None,
    ) -> FormTask:
        """Validate and submit final values; the submission is immutable afterwards."""

        self._require_open("submit", immutable=True)
        normalized = self._require_assignee_actor(actor, "submit")
        cleaned = validate_submission(self.schema, values, partial=False)
        timestamp = ensure_utc(at, field_name="at") if at is not None else utc_now()
        entry = self._entry(
            normalized,
            timestamp,
            TaskAction.SUBMITTED,
            None,
            FormTaskStatus.SUBMITTED,
        )
        return replace(
            self,
            status=FormTaskStatus.SUBMITTED,
            values=cleaned,
            submitted_at=timestamp,
            updated_at=timestamp,
            history=(*self.history, entry),
            version=self.version + 1,
        )

    def _decide(
        self,
        actor: str,
        *,
        decision: FormTaskStatus,
        action: TaskAction,
        comment: str | None,
        at: datetime | None,
    ) -> FormTask:
        normalized = _validate_identifier(actor, field_name="actor")
        if self.status is not FormTaskStatus.SUBMITTED:
            raise SubmissionStateError(
                self.task_id,
                state=self.status.value,
                operation=decision.value,
            )
        note = _validate_note(comment, field_name="comment")
        timestamp = ensure_utc(at, field_name="at") if at is not None else utc_now()
        entry = self._entry(normalized, timestamp, action, note, decision)
        return replace(
            self,
            status=decision,
            decision_comment=note,
            decided_at=timestamp,
            updated_at=timestamp,
            history=(*self.history, entry),
            version=self.version + 1,
        )

    def approve(
        self,
        actor: str,
        *,
        comment: str | None = None,
        at: datetime | None = None,
    ) -> FormTask:
        """Approve a submitted task."""

        return self._decide(
            actor,
            decision=FormTaskStatus.APPROVED,
            action=TaskAction.APPROVED,
            comment=comment,
            at=at,
        )

    def reject(
        self,
        actor: str,
        *,
        comment: str | None = None,
        at: datetime | None = None,
    ) -> FormTask:
        """Reject a submitted task."""

        return self._decide(
            actor,
            decision=FormTaskStatus.REJECTED,
            action=TaskAction.REJECTED,
            comment=comment,
            at=at,
        )

    def expire(self, *, at: datetime | None = None, actor: str = "system") -> FormTask:
        """Expire an open or submitted task."""

        normalized = _validate_identifier(actor, field_name="actor")
        if self.is_terminal:
            raise SubmissionStateError(self.task_id, state=self.status.value, operation="expire")
        timestamp = ensure_utc(at, field_name="at") if at is not None else utc_now()
        entry = self._entry(
            normalized,
            timestamp,
            TaskAction.EXPIRED,
            "task expired",
            FormTaskStatus.EXPIRED,
        )
        return replace(
            self,
            status=FormTaskStatus.EXPIRED,
            updated_at=timestamp,
            history=(*self.history, entry),
            version=self.version + 1,
        )

    def cancel(
        self,
        actor: str,
        *,
        note: str | None = None,
        at: datetime | None = None,
    ) -> FormTask:
        """Cancel a non-terminal task."""

        normalized = _validate_identifier(actor, field_name="actor")
        if self.is_terminal:
            raise SubmissionStateError(self.task_id, state=self.status.value, operation="cancel")
        validated_note = _validate_note(note)
        timestamp = ensure_utc(at, field_name="at") if at is not None else utc_now()
        entry = self._entry(
            normalized,
            timestamp,
            TaskAction.CANCELLED,
            validated_note,
            FormTaskStatus.CANCELLED,
        )
        return replace(
            self,
            status=FormTaskStatus.CANCELLED,
            updated_at=timestamp,
            history=(*self.history, entry),
            version=self.version + 1,
        )

    def delegate(
        self,
        to_user: str,
        actor: str,
        *,
        note: str | None = None,
        at: datetime | None = None,
    ) -> FormTask:
        """Reassign an open task to another user and append an audit entry."""

        self._require_open("delegate")
        normalized_actor = _validate_identifier(actor, field_name="actor")
        target = _validate_identifier(to_user, field_name="to_user")
        if self.assignee_type is AssigneeType.USER and target == self.assignee:
            raise AssignmentConflictError(
                self.task_id,
                actor=normalized_actor,
                reason="delegation target is already the assignee",
            )
        validated_note = _validate_note(note)
        timestamp = ensure_utc(at, field_name="at") if at is not None else utc_now()
        previous = self.assignee
        audit_note = f"delegated from {previous}"
        if validated_note:
            audit_note = f"{audit_note}: {validated_note}"
        entry = self._entry(
            normalized_actor,
            timestamp,
            TaskAction.DELEGATED,
            audit_note,
            self.status,
        )
        return replace(
            self,
            assignee=target,
            assignee_type=AssigneeType.USER,
            claimed_by=target if self.status is FormTaskStatus.IN_PROGRESS else None,
            delegated_from=previous,
            updated_at=timestamp,
            history=(*self.history, entry),
            version=self.version + 1,
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize the task to JSON-compatible primitives."""

        return {
            "task_id": self.task_id,
            "schema_id": self.schema.id,
            "schema_version": self.schema.version,
            "assignee": self.assignee,
            "assignee_type": self.assignee_type.value,
            "status": self.status.value,
            "values": _serialize_value(self.values),
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
            "due_at": self.due_at.isoformat() if self.due_at else None,
            "submitted_at": self.submitted_at.isoformat() if self.submitted_at else None,
            "decided_at": self.decided_at.isoformat() if self.decided_at else None,
            "decision_comment": self.decision_comment,
            "escalation_threshold_seconds": self.escalation_threshold.total_seconds(),
            "at_risk_ratio": self.at_risk_ratio,
            "escalated": self.escalated,
            "claimed_by": self.claimed_by,
            "delegated_from": self.delegated_from,
            "history": [entry.to_dict() for entry in self.history],
            "version": self.version,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any], schema: FormSchema) -> FormTask:
        """Deserialize and validate a task pinned to ``schema``."""

        if not isinstance(raw, Mapping):
            raise AssignmentValidationError("task state must be an object")
        required = {
            "task_id", "schema_id", "schema_version", "assignee", "assignee_type",
            "status", "created_at", "updated_at",
        }
        missing = sorted(required - set(raw))
        if missing:
            raise AssignmentValidationError(f"task state is missing {missing[0]!r}")
        if raw["schema_id"] != schema.id or raw["schema_version"] != schema.version:
            raise AssignmentValidationError("task schema id/version does not match pinned schema")
        status = _coerce_status(raw["status"])
        raw_values = raw.get("values", {})
        if not isinstance(raw_values, Mapping):
            raise AssignmentValidationError("task values must be an object")
        partial = status not in {
            FormTaskStatus.SUBMITTED,
            FormTaskStatus.APPROVED,
            FormTaskStatus.REJECTED,
        }
        cleaned = validate_submission(schema, raw_values, partial=partial)
        history_raw = raw.get("history", [])
        if not isinstance(history_raw, list):
            raise AssignmentValidationError("task history must be a list")
        history = tuple(TaskHistoryEntry.from_dict(item) for item in history_raw)
        threshold_seconds = raw.get("escalation_threshold_seconds", DEFAULT_ESCALATION_THRESHOLD.total_seconds())
        if isinstance(threshold_seconds, bool) or not isinstance(threshold_seconds, (int, float)) or threshold_seconds < 0:
            raise AssignmentValidationError("escalation_threshold_seconds must be non-negative")
        due_raw = raw.get("due_at")
        submitted_raw = raw.get("submitted_at")
        decided_raw = raw.get("decided_at")
        return cls(
            task_id=raw["task_id"],
            schema=schema,
            assignee=raw["assignee"],
            assignee_type=raw["assignee_type"],
            status=status,
            values=cleaned,
            created_at=_parse_utc(raw["created_at"], field_name="created_at"),
            updated_at=_parse_utc(raw["updated_at"], field_name="updated_at"),
            due_at=_parse_utc(due_raw, field_name="due_at") if due_raw is not None else None,
            submitted_at=_parse_utc(submitted_raw, field_name="submitted_at") if submitted_raw is not None else None,
            decided_at=_parse_utc(decided_raw, field_name="decided_at") if decided_raw is not None else None,
            decision_comment=raw.get("decision_comment"),
            escalation_threshold=timedelta(seconds=float(threshold_seconds)),
            at_risk_ratio=raw.get("at_risk_ratio", DEFAULT_AT_RISK_RATIO),
            escalated=raw.get("escalated", False),
            claimed_by=raw.get("claimed_by"),
            delegated_from=raw.get("delegated_from"),
            history=history,
            version=raw.get("version", 1),
        )


__all__ = [
    "DEFAULT_AT_RISK_RATIO",
    "DEFAULT_ESCALATION_THRESHOLD",
    "MAX_NOTE_LENGTH",
    "AssigneeType",
    "FormTask",
    "FormTaskStatus",
    "SlaStatus",
    "TaskAction",
    "TaskHistoryEntry",
    "TaskStatus",
    "ensure_utc",
    "utc_now",
]
