"""Immutable models and policy evaluation for FlowForge approvals."""

from __future__ import annotations

import json
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from .errors import ApprovalValidationError

MAX_IDENTIFIER_LENGTH = 128
MAX_TITLE_LENGTH = 200
MAX_DESCRIPTION_LENGTH = 2_000
MAX_COMMENT_LENGTH = 1_000
MAX_CHANNEL_LENGTH = 64
MAX_IDEMPOTENCY_KEY_LENGTH = 255
MAX_APPROVERS = 100
MAX_PAYLOAD_SUMMARY_BYTES = 4_096
MAX_PAYLOAD_DEPTH = 4
MAX_PAYLOAD_ITEMS = 64
MAX_PAYLOAD_KEY_LENGTH = 64
MAX_PAYLOAD_STRING_LENGTH = 512
REDACTED_VALUE = "[REDACTED]"

_CONTROL_CHARACTERS = frozenset(chr(code) for code in range(32)) | {"\x7f"}
_SENSITIVE_KEY_FRAGMENTS = (
    "password",
    "passwd",
    "secret",
    "token",
    "api_key",
    "apikey",
    "authorization",
    "cookie",
    "credential",
    "private_key",
    "access_key",
    "session_id",
)
_TERMINAL_STATES = frozenset(
    {
        "approved",
        "rejected",
        "expired",
        "cancelled",
    }
)


def utc_now() -> datetime:
    """Return the current timezone-aware UTC timestamp."""

    return datetime.now(timezone.utc)


def ensure_utc(value: object, *, field_name: str) -> datetime:
    """Validate a datetime and normalize it to timezone-aware UTC."""

    if not isinstance(value, datetime):
        raise ApprovalValidationError(
            f"{field_name} must be a datetime",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def format_utc(value: datetime) -> str:
    """Format a timestamp in stable UTC ISO-8601 form."""

    return ensure_utc(value, field_name="timestamp").isoformat(timespec="microseconds")


def validate_identifier(
    value: object,
    *,
    field_name: str,
    max_length: int = MAX_IDENTIFIER_LENGTH,
) -> str:
    """Validate a non-empty identifier without echoing its value in errors."""

    if not isinstance(value, str) or not value.strip():
        raise ApprovalValidationError(
            f"{field_name} must be a non-empty string",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    if len(value) > max_length:
        raise ApprovalValidationError(
            f"{field_name} must be at most {max_length} characters",
            details={"field": field_name, "length": len(value), "max_length": max_length},
        )
    if any(character in _CONTROL_CHARACTERS for character in value):
        raise ApprovalValidationError(
            f"{field_name} contains unsupported control characters",
            details={"field": field_name},
        )
    return value


def _validate_optional_identifier(
    value: object,
    *,
    field_name: str,
    max_length: int = MAX_IDENTIFIER_LENGTH,
) -> str | None:
    if value is None:
        return None
    return validate_identifier(value, field_name=field_name, max_length=max_length)


def _validate_text(
    value: object,
    *,
    field_name: str,
    max_length: int,
) -> str:
    if not isinstance(value, str):
        raise ApprovalValidationError(
            f"{field_name} must be a string",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    if len(value) > max_length:
        raise ApprovalValidationError(
            f"{field_name} must be at most {max_length} characters",
            details={"field": field_name, "length": len(value), "max_length": max_length},
        )
    if "\x00" in value:
        raise ApprovalValidationError(
            f"{field_name} must not contain NUL characters",
            details={"field": field_name},
        )
    return value


def _normalize_identifiers(
    values: object,
    *,
    field_name: str,
) -> tuple[str, ...]:
    if values is None:
        return ()
    if isinstance(values, (str, bytes, bytearray)) or not isinstance(values, Iterable):
        raise ApprovalValidationError(
            f"{field_name} must be an iterable of identifiers",
            details={"field": field_name, "value_type": type(values).__name__},
        )
    normalized: list[str] = []
    seen: set[str] = set()
    for value in values:
        identifier = validate_identifier(value, field_name=field_name)
        if identifier not in seen:
            seen.add(identifier)
            normalized.append(identifier)
    if len(normalized) > MAX_APPROVERS:
        raise ApprovalValidationError(
            f"{field_name} must contain at most {MAX_APPROVERS} entries",
            details={"field": field_name, "max_length": MAX_APPROVERS},
        )
    return tuple(normalized)


class ApprovalState(StrEnum):
    """Lifecycle states for an approval request."""

    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"
    CANCELLED = "cancelled"
    ESCALATED = "escalated"


class Verdict(StrEnum):
    """Decisions an approver may record."""

    APPROVE = "approve"
    REJECT = "reject"
    ABSTAIN = "abstain"


class ApprovalPolicyKind(StrEnum):
    """Supported approval aggregation policies."""

    ANY_ONE = "any_one"
    ALL = "all"
    MAJORITY = "majority"
    QUORUM = "quorum"


def _coerce_policy_kind(value: object) -> ApprovalPolicyKind:
    if isinstance(value, ApprovalPolicyKind):
        return value
    if not isinstance(value, str):
        raise ApprovalValidationError(
            "approval policy kind must be a string or ApprovalPolicyKind",
            details={"field": "policy", "value_type": type(value).__name__},
        )
    normalized = value.strip().lower().replace("-", "_")
    try:
        return ApprovalPolicyKind(normalized)
    except ValueError as exc:
        raise ApprovalValidationError(
            "approval policy kind must be any_one, all, majority, or quorum",
            details={"field": "policy", "allowed": tuple(item.value for item in ApprovalPolicyKind)},
        ) from exc


def _coerce_state(value: object) -> ApprovalState:
    if isinstance(value, ApprovalState):
        return value
    if not isinstance(value, str):
        raise ApprovalValidationError(
            "state must be a string or ApprovalState",
            details={"field": "state", "value_type": type(value).__name__},
        )
    try:
        return ApprovalState(value.strip().lower())
    except ValueError as exc:
        raise ApprovalValidationError(
            "state is not a supported approval state",
            details={"field": "state", "allowed": tuple(item.value for item in ApprovalState)},
        ) from exc


def _coerce_verdict(value: object) -> Verdict:
    if isinstance(value, Verdict):
        return value
    if not isinstance(value, str):
        raise ApprovalValidationError(
            "verdict must be a string or Verdict",
            details={"field": "verdict", "value_type": type(value).__name__},
        )
    try:
        return Verdict(value.strip().lower())
    except ValueError as exc:
        raise ApprovalValidationError(
            "verdict must be approve, reject, or abstain",
            details={"field": "verdict", "allowed": tuple(item.value for item in Verdict)},
        ) from exc


def _coerce_positive_int(
    value: object,
    *,
    field_name: str,
    minimum: int = 1,
    maximum: int = MAX_APPROVERS,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ApprovalValidationError(
            f"{field_name} must be an integer",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    if value < minimum or value > maximum:
        raise ApprovalValidationError(
            f"{field_name} must be between {minimum} and {maximum}",
            details={"field": field_name, "value": value, "minimum": minimum, "maximum": maximum},
        )
    return value


@dataclass(frozen=True, slots=True)
class ApprovalPolicy:
    """Validated approval aggregation policy and optional quorum threshold."""

    kind: ApprovalPolicyKind
    quorum: int | None = None

    def __post_init__(self) -> None:
        kind = _coerce_policy_kind(self.kind)
        object.__setattr__(self, "kind", kind)
        if kind is ApprovalPolicyKind.QUORUM:
            if self.quorum is None:
                raise ApprovalValidationError(
                    "QUORUM policy requires a positive quorum value",
                    details={"field": "policy.quorum"},
                )
            object.__setattr__(
                self,
                "quorum",
                _coerce_positive_int(self.quorum, field_name="policy.quorum"),
            )
        elif self.quorum is not None:
            raise ApprovalValidationError(
                "quorum may only be set for QUORUM policies",
                details={"field": "policy.quorum", "kind": kind.value},
            )

    @classmethod
    def any_one(cls) -> ApprovalPolicy:
        """Return an ANY_ONE policy."""

        return cls(ApprovalPolicyKind.ANY_ONE)

    @classmethod
    def all(cls) -> ApprovalPolicy:
        """Return an ALL policy."""

        return cls(ApprovalPolicyKind.ALL)

    @classmethod
    def majority(cls) -> ApprovalPolicy:
        """Return a strict-majority policy."""

        return cls(ApprovalPolicyKind.MAJORITY)

    @classmethod
    def of_quorum(cls, count: int) -> ApprovalPolicy:
        """Return a QUORUM policy requiring ``count`` approvals."""

        return cls(ApprovalPolicyKind.QUORUM, quorum=count)

    def approvals_needed(self, approver_count: int) -> int:
        """Return the affirmative approvals required for an approver population."""

        count = _coerce_positive_int(
            approver_count,
            field_name="approver_count",
            maximum=MAX_APPROVERS,
        )
        if self.kind is ApprovalPolicyKind.ANY_ONE:
            return 1
        if self.kind is ApprovalPolicyKind.ALL:
            return count
        if self.kind is ApprovalPolicyKind.MAJORITY:
            return (count // 2) + 1
        if self.quorum is None:
            raise ApprovalValidationError(
                "QUORUM policy is missing its quorum value",
                details={"field": "policy.quorum"},
            )
        return self.quorum

    @property
    def label(self) -> str:
        """Return a compact human-readable policy label."""

        if self.kind is ApprovalPolicyKind.QUORUM:
            return f"QUORUM({self.quorum})"
        return self.kind.value.upper()

    def to_dict(self) -> dict[str, Any]:
        """Serialize the policy to JSON-compatible primitives."""

        return {"kind": self.kind.value, "quorum": self.quorum}


def _coerce_policy(value: object) -> ApprovalPolicy:
    if isinstance(value, ApprovalPolicy):
        return value
    if isinstance(value, ApprovalPolicyKind):
        return ApprovalPolicy(value)
    if isinstance(value, Mapping):
        unknown = set(value) - {"kind", "quorum"}
        if unknown or "kind" not in value:
            raise ApprovalValidationError(
                "policy mapping must contain only kind and optional quorum",
                details={"field": "policy"},
            )
        return ApprovalPolicy(value["kind"], value.get("quorum"))
    if isinstance(value, (tuple, list)) and len(value) == 2:
        return ApprovalPolicy(value[0], value[1])
    if isinstance(value, str):
        raw = value.strip()
        normalized = raw.lower().replace("-", "_")
        if normalized.startswith("quorum(") and normalized.endswith(")"):
            try:
                quorum_value = int(normalized[len("quorum(") : -1].strip())
            except ValueError as exc:
                raise ApprovalValidationError(
                    "QUORUM policy string must be formatted as QUORUM(n)",
                    details={"field": "policy"},
                ) from exc
            return ApprovalPolicy.of_quorum(quorum_value)
        if normalized.startswith("quorum:") or normalized.startswith("quorum="):
            try:
                quorum_value = int(normalized.split(":", 1)[-1].split("=", 1)[-1].strip())
            except ValueError as exc:
                raise ApprovalValidationError(
                    "QUORUM policy string must include an integer threshold",
                    details={"field": "policy"},
                ) from exc
            return ApprovalPolicy.of_quorum(quorum_value)
        return ApprovalPolicy(_coerce_policy_kind(raw))
    raise ApprovalValidationError(
        "policy must be an ApprovalPolicy, policy kind, or supported string",
        details={"field": "policy", "value_type": type(value).__name__},
    )


@dataclass(frozen=True, slots=True)
class Decision:
    """One immutable approver decision."""

    approver: str
    verdict: Verdict
    decided_at: datetime
    comment: str = ""
    channel: str = "api"

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "approver",
            validate_identifier(self.approver, field_name="decision.approver"),
        )
        object.__setattr__(self, "verdict", _coerce_verdict(self.verdict))
        object.__setattr__(
            self,
            "decided_at",
            ensure_utc(self.decided_at, field_name="decision.decided_at"),
        )
        object.__setattr__(
            self,
            "comment",
            _validate_text(self.comment, field_name="decision.comment", max_length=MAX_COMMENT_LENGTH),
        )
        object.__setattr__(
            self,
            "channel",
            validate_identifier(
                self.channel,
                field_name="decision.channel",
                max_length=MAX_CHANNEL_LENGTH,
            ),
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize the decision to JSON-compatible primitives."""

        return {
            "approver": self.approver,
            "verdict": self.verdict.value,
            "decided_at": format_utc(self.decided_at),
            "comment": self.comment,
            "channel": self.channel,
        }


def _is_sensitive_key(key: str) -> bool:
    normalized = key.strip().lower().replace("-", "_").replace(" ", "_")
    return any(fragment in normalized for fragment in _SENSITIVE_KEY_FRAGMENTS)


def _freeze_json_value(
    value: object,
    *,
    path: str,
    depth: int,
    budget: list[int],
    active: set[int],
) -> Any:
    budget[0] += 1
    if budget[0] > MAX_PAYLOAD_ITEMS:
        raise ApprovalValidationError(
            f"payload_summary exceeds {MAX_PAYLOAD_ITEMS} items",
            details={"field": "payload_summary", "max_items": MAX_PAYLOAD_ITEMS},
        )
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ApprovalValidationError(
                f"payload_summary at {path} must contain finite numbers",
                details={"field": "payload_summary", "path": path},
            )
        return value
    if isinstance(value, str):
        if len(value) > MAX_PAYLOAD_STRING_LENGTH:
            raise ApprovalValidationError(
                f"payload_summary string at {path} exceeds {MAX_PAYLOAD_STRING_LENGTH} characters",
                details={
                    "field": "payload_summary",
                    "path": path,
                    "max_length": MAX_PAYLOAD_STRING_LENGTH,
                },
            )
        return value
    if isinstance(value, Mapping):
        if depth >= MAX_PAYLOAD_DEPTH:
            raise ApprovalValidationError(
                f"payload_summary exceeds nesting depth {MAX_PAYLOAD_DEPTH}",
                details={"field": "payload_summary", "path": path, "max_depth": MAX_PAYLOAD_DEPTH},
            )
        value_id = id(value)
        if value_id in active:
            raise ApprovalValidationError(
                "payload_summary must not contain circular references",
                details={"field": "payload_summary", "path": path},
            )
        active.add(value_id)
        frozen: dict[str, Any] = {}
        try:
            for key, nested in value.items():
                if not isinstance(key, str):
                    raise ApprovalValidationError(
                        "payload_summary keys must be strings",
                        details={"field": "payload_summary", "path": path},
                    )
                if not key or len(key) > MAX_PAYLOAD_KEY_LENGTH or any(
                    character in _CONTROL_CHARACTERS for character in key
                ):
                    raise ApprovalValidationError(
                        f"payload_summary key at {path} is invalid or too long",
                        details={
                            "field": "payload_summary",
                            "path": path,
                            "max_key_length": MAX_PAYLOAD_KEY_LENGTH,
                        },
                    )
                if _is_sensitive_key(key):
                    frozen[key] = REDACTED_VALUE
                else:
                    frozen[key] = _freeze_json_value(
                        nested,
                        path=f"{path}.{key}",
                        depth=depth + 1,
                        budget=budget,
                        active=active,
                    )
        finally:
            active.remove(value_id)
        return MappingProxyType(frozen)
    if isinstance(value, (list, tuple)):
        if depth >= MAX_PAYLOAD_DEPTH:
            raise ApprovalValidationError(
                f"payload_summary exceeds nesting depth {MAX_PAYLOAD_DEPTH}",
                details={"field": "payload_summary", "path": path, "max_depth": MAX_PAYLOAD_DEPTH},
            )
        value_id = id(value)
        if value_id in active:
            raise ApprovalValidationError(
                "payload_summary must not contain circular references",
                details={"field": "payload_summary", "path": path},
            )
        active.add(value_id)
        try:
            return tuple(
                _freeze_json_value(
                    item,
                    path=f"{path}[{index}]",
                    depth=depth + 1,
                    budget=budget,
                    active=active,
                )
                for index, item in enumerate(value)
            )
        finally:
            active.remove(value_id)
    raise ApprovalValidationError(
        f"payload_summary at {path} is not JSON-compatible",
        details={"field": "payload_summary", "path": path, "value_type": type(value).__name__},
    )


def thaw_payload_summary(value: Any) -> Any:
    """Return a mutable JSON-compatible copy of a frozen payload summary."""

    if isinstance(value, Mapping):
        return {key: thaw_payload_summary(nested) for key, nested in value.items()}
    if isinstance(value, (list, tuple)):
        return [thaw_payload_summary(item) for item in value]
    return value


def sanitize_payload_summary(value: object) -> Mapping[str, Any]:
    """Validate, redact, freeze, and size-limit a payload summary mapping.

    Sensitive keys such as passwords, tokens, credentials, and API keys are
    replaced with ``"[REDACTED]"`` before the summary is persisted in memory.
    """

    if not isinstance(value, Mapping):
        raise ApprovalValidationError(
            "payload_summary must be a mapping",
            details={"field": "payload_summary", "value_type": type(value).__name__},
        )
    frozen = _freeze_json_value(
        value,
        path="payload_summary",
        depth=0,
        budget=[0],
        active=set(),
    )
    if not isinstance(frozen, Mapping):
        raise ApprovalValidationError(
            "payload_summary must be a mapping",
            details={"field": "payload_summary"},
        )
    encoded = json.dumps(
        thaw_payload_summary(frozen),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    if len(encoded) > MAX_PAYLOAD_SUMMARY_BYTES:
        raise ApprovalValidationError(
            f"payload_summary exceeds {MAX_PAYLOAD_SUMMARY_BYTES} serialized bytes",
            details={
                "field": "payload_summary",
                "max_bytes": MAX_PAYLOAD_SUMMARY_BYTES,
            },
        )
    return frozen


@dataclass(frozen=True, slots=True)
class ReminderRecord:
    """History entry for one reminder notification."""

    reminded_at: datetime
    scheduled_for: datetime
    reminder_number: int

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "reminded_at",
            ensure_utc(self.reminded_at, field_name="reminder.reminded_at"),
        )
        object.__setattr__(
            self,
            "scheduled_for",
            ensure_utc(self.scheduled_for, field_name="reminder.scheduled_for"),
        )
        object.__setattr__(
            self,
            "reminder_number",
            _coerce_positive_int(
                self.reminder_number,
                field_name="reminder.reminder_number",
                maximum=1_000_000,
            ),
        )


@dataclass(frozen=True, slots=True)
class EscalationRecord:
    """History entry for one escalation event."""

    escalated_at: datetime
    groups: tuple[str, ...]
    escalation_number: int

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "escalated_at",
            ensure_utc(self.escalated_at, field_name="escalation.escalated_at"),
        )
        object.__setattr__(
            self,
            "groups",
            _normalize_identifiers(self.groups, field_name="escalation.groups"),
        )
        if not self.groups:
            raise ApprovalValidationError(
                "escalation.groups must not be empty",
                details={"field": "escalation.groups"},
            )
        object.__setattr__(
            self,
            "escalation_number",
            _coerce_positive_int(
                self.escalation_number,
                field_name="escalation.escalation_number",
                maximum=1_000_000,
            ),
        )


@dataclass(frozen=True, slots=True)
class ApprovalRequest:
    """Immutable human approval request with policy-derived helpers."""

    request_id: str
    run_id: str
    workflow_id: str
    node_id: str
    title: str
    requester: str
    created_at: datetime
    expires_at: datetime
    tenant_id: str | None = None
    description: str = ""
    payload_summary: Mapping[str, Any] = field(default_factory=dict)
    approver_users: tuple[str, ...] = ()
    approver_groups: tuple[str, ...] = ()
    policy: ApprovalPolicy = field(default_factory=ApprovalPolicy.any_one)
    state: ApprovalState = ApprovalState.PENDING
    decisions: tuple[Decision, ...] = ()
    separation_of_duties: bool = True
    idempotency_key: str | None = None
    version: int = 1
    escalated_to_groups: tuple[str, ...] = ()
    reminder_history: tuple[ReminderRecord, ...] = ()
    escalation_history: tuple[EscalationRecord, ...] = ()
    expired_at: datetime | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "request_id",
            validate_identifier(self.request_id, field_name="request_id"),
        )
        object.__setattr__(self, "run_id", validate_identifier(self.run_id, field_name="run_id"))
        object.__setattr__(
            self,
            "workflow_id",
            validate_identifier(self.workflow_id, field_name="workflow_id"),
        )
        object.__setattr__(self, "node_id", validate_identifier(self.node_id, field_name="node_id"))
        object.__setattr__(
            self,
            "tenant_id",
            _validate_optional_identifier(self.tenant_id, field_name="tenant_id"),
        )
        title = validate_identifier(self.title, field_name="title", max_length=MAX_TITLE_LENGTH)
        object.__setattr__(self, "title", title)
        object.__setattr__(
            self,
            "description",
            _validate_text(self.description, field_name="description", max_length=MAX_DESCRIPTION_LENGTH),
        )
        object.__setattr__(
            self,
            "payload_summary",
            sanitize_payload_summary(self.payload_summary),
        )
        object.__setattr__(
            self,
            "requester",
            validate_identifier(self.requester, field_name="requester"),
        )
        approver_users = _normalize_identifiers(self.approver_users, field_name="approver_users")
        approver_groups = _normalize_identifiers(self.approver_groups, field_name="approver_groups")
        if not approver_users and not approver_groups:
            raise ApprovalValidationError(
                "an approval request requires at least one approver user or group",
                details={"field": "approver_users"},
            )
        if len(approver_users) + len(approver_groups) > MAX_APPROVERS:
            raise ApprovalValidationError(
                f"approval request must have at most {MAX_APPROVERS} approver designators",
                details={"field": "approver_users", "max_length": MAX_APPROVERS},
            )
        object.__setattr__(self, "approver_users", approver_users)
        object.__setattr__(self, "approver_groups", approver_groups)
        policy = _coerce_policy(self.policy)
        object.__setattr__(self, "policy", policy)
        if policy.kind is ApprovalPolicyKind.QUORUM:
            if policy.quorum is None:
                raise ApprovalValidationError(
                    "QUORUM policy requires a quorum value",
                    details={"field": "policy.quorum"},
                )
            if not approver_groups and policy.quorum > len(approver_users):
                raise ApprovalValidationError(
                    "policy.quorum cannot exceed the number of approver users",
                    details={
                        "field": "policy.quorum",
                        "quorum": policy.quorum,
                        "approver_count": len(approver_users),
                    },
                )
        created_at = ensure_utc(self.created_at, field_name="created_at")
        expires_at = ensure_utc(self.expires_at, field_name="expires_at")
        if expires_at <= created_at:
            raise ApprovalValidationError(
                "expires_at must be later than created_at",
                details={"field": "expires_at"},
            )
        object.__setattr__(self, "created_at", created_at)
        object.__setattr__(self, "expires_at", expires_at)
        object.__setattr__(self, "state", _coerce_state(self.state))
        if not isinstance(self.separation_of_duties, bool):
            raise ApprovalValidationError(
                "separation_of_duties must be a boolean",
                details={"field": "separation_of_duties"},
            )
        if (
            self.separation_of_duties
            and not approver_groups
            and len(approver_users) == 1
            and approver_users[0] == self.requester
        ):
            raise ApprovalValidationError(
                "requester cannot be the sole approver when separation of duties is enabled",
                details={"field": "approver_users", "reason": "separation_of_duties"},
            )
        if isinstance(self.decisions, (str, bytes, bytearray)) or not isinstance(
            self.decisions, Iterable
        ):
            raise ApprovalValidationError(
                "decisions must be an iterable of Decision objects",
                details={"field": "decisions", "value_type": type(self.decisions).__name__},
            )
        normalized_decisions: list[Decision] = []
        for decision in self.decisions:
            if not isinstance(decision, Decision):
                raise ApprovalValidationError(
                    "decisions must contain only Decision objects",
                    details={"field": "decisions", "value_type": type(decision).__name__},
                )
            normalized_decisions.append(decision)
        object.__setattr__(self, "decisions", tuple(normalized_decisions))
        object.__setattr__(
            self,
            "idempotency_key",
            _validate_optional_identifier(
                self.idempotency_key,
                field_name="idempotency_key",
                max_length=MAX_IDEMPOTENCY_KEY_LENGTH,
            ),
        )
        if isinstance(self.version, bool) or not isinstance(self.version, int) or self.version < 1:
            raise ApprovalValidationError(
                "version must be a positive integer",
                details={"field": "version", "value_type": type(self.version).__name__},
            )
        object.__setattr__(
            self,
            "escalated_to_groups",
            _normalize_identifiers(self.escalated_to_groups, field_name="escalated_to_groups"),
        )
        if isinstance(self.reminder_history, (str, bytes, bytearray)) or not isinstance(
            self.reminder_history, Iterable
        ):
            raise ApprovalValidationError(
                "reminder_history must be an iterable of ReminderRecord objects",
                details={"field": "reminder_history"},
            )
        reminder_history = tuple(self.reminder_history)
        if any(not isinstance(record, ReminderRecord) for record in reminder_history):
            raise ApprovalValidationError(
                "reminder_history must contain only ReminderRecord objects",
                details={"field": "reminder_history"},
            )
        object.__setattr__(self, "reminder_history", reminder_history)
        if isinstance(self.escalation_history, (str, bytes, bytearray)) or not isinstance(
            self.escalation_history, Iterable
        ):
            raise ApprovalValidationError(
                "escalation_history must be an iterable of EscalationRecord objects",
                details={"field": "escalation_history"},
            )
        escalation_history = tuple(self.escalation_history)
        if any(not isinstance(record, EscalationRecord) for record in escalation_history):
            raise ApprovalValidationError(
                "escalation_history must contain only EscalationRecord objects",
                details={"field": "escalation_history"},
            )
        object.__setattr__(self, "escalation_history", escalation_history)
        object.__setattr__(
            self,
            "expired_at",
            None
            if self.expired_at is None
            else ensure_utc(self.expired_at, field_name="expired_at"),
        )

    @property
    def payload(self) -> Mapping[str, Any]:
        """Alias for the sanitized payload summary."""

        return self.payload_summary

    @property
    def approver_designator_count(self) -> int:
        """Return the number of unique user and group approver designators."""

        return len(self.approver_users) + len(self.approver_groups)

    @property
    def approvals_needed(self) -> int:
        """Return the number of affirmative approvals required by policy."""

        return self.policy.approvals_needed(self.approver_designator_count)

    @property
    def latest_decisions(self) -> Mapping[str, Decision]:
        """Return a frozen map of each approver's latest decision."""

        latest: dict[str, Decision] = {}
        for decision in self.decisions:
            latest[decision.approver] = decision
        return MappingProxyType(latest)

    @property
    def approval_count(self) -> int:
        """Return the count of distinct approvers whose latest verdict is approve."""

        return sum(1 for decision in self.latest_decisions.values() if decision.verdict is Verdict.APPROVE)

    @property
    def rejection_count(self) -> int:
        """Return the count of distinct approvers whose latest verdict is reject."""

        return sum(1 for decision in self.latest_decisions.values() if decision.verdict is Verdict.REJECT)

    @property
    def abstention_count(self) -> int:
        """Return the count of distinct approvers whose latest verdict is abstain."""

        return sum(1 for decision in self.latest_decisions.values() if decision.verdict is Verdict.ABSTAIN)

    @property
    def effective_groups(self) -> tuple[str, ...]:
        """Return original and escalated group designators without duplicates."""

        groups: list[str] = []
        seen: set[str] = set()
        for group_id in (*self.approver_groups, *self.escalated_to_groups):
            if group_id not in seen:
                seen.add(group_id)
                groups.append(group_id)
        return tuple(groups)

    def evaluate_outcome(self) -> ApprovalState | None:
        """Evaluate the policy against effective decisions.

        The return value is ``APPROVED`` or ``REJECTED`` when policy dictates an
        outcome, and ``None`` while more decisions are needed. Rejection in ALL
        mode short-circuits immediately. Majority and quorum thresholds are
        computed against the full eligible approver population, so abstentions
        never reduce the affirmative threshold.
        """

        population = self.approver_designator_count
        latest = self.latest_decisions
        approve_count = sum(1 for decision in latest.values() if decision.verdict is Verdict.APPROVE)
        reject_count = sum(1 for decision in latest.values() if decision.verdict is Verdict.REJECT)
        undecided = max(0, population - len(latest))

        if self.policy.kind is ApprovalPolicyKind.ANY_ONE:
            if approve_count >= 1:
                return ApprovalState.APPROVED
            if undecided == 0:
                return ApprovalState.REJECTED
            return None

        if self.policy.kind is ApprovalPolicyKind.ALL:
            if reject_count >= 1:
                return ApprovalState.REJECTED
            if approve_count >= population:
                return ApprovalState.APPROVED
            if undecided == 0:
                return ApprovalState.REJECTED
            return None

        if self.policy.kind is ApprovalPolicyKind.MAJORITY:
            required = (population // 2) + 1
            if approve_count >= required:
                return ApprovalState.APPROVED
            if approve_count + undecided < required:
                return ApprovalState.REJECTED
            return None

        if self.policy.quorum is None:
            raise ApprovalValidationError(
                "QUORUM policy is missing its quorum value",
                details={"field": "policy.quorum"},
            )
        required = self.policy.quorum
        if approve_count >= required:
            return ApprovalState.APPROVED
        if not self.approver_groups and approve_count + undecided < required:
            return ApprovalState.REJECTED
        return None

    @property
    def outcome(self) -> ApprovalState | None:
        """Return the derived policy outcome, if terminal."""

        return self.evaluate_outcome()

    @property
    def is_decided(self) -> bool:
        """Return whether policy evaluation has reached an approval or rejection."""

        return self.evaluate_outcome() is not None

    @property
    def is_terminal(self) -> bool:
        """Return whether the request is in a terminal non-escalated state."""

        return self.state.value in _TERMINAL_STATES

    @property
    def is_open(self) -> bool:
        """Return whether the request can still accept decisions."""

        return self.state in (ApprovalState.PENDING, ApprovalState.ESCALATED)


def approvals_needed(request: ApprovalRequest) -> int:
    """Return the affirmative approvals needed for ``request``."""

    if not isinstance(request, ApprovalRequest):
        raise ApprovalValidationError("request must be an ApprovalRequest")
    return request.approvals_needed


def evaluate_outcome(request: ApprovalRequest) -> ApprovalState | None:
    """Evaluate a request's current decisions using its policy."""

    if not isinstance(request, ApprovalRequest):
        raise ApprovalValidationError("request must be an ApprovalRequest")
    return request.evaluate_outcome()


class AuditEventType(StrEnum):
    """Audit events emitted by the approval service."""

    CREATED = "created"
    DECISION = "decision"
    DECIDED = "decided"
    EXPIRED = "expired"
    ESCALATED = "escalated"
    CANCELLED = "cancelled"
    REMINDED = "reminded"


def _coerce_audit_event_type(value: object) -> AuditEventType:
    if isinstance(value, AuditEventType):
        return value
    if not isinstance(value, str):
        raise ApprovalValidationError("audit event_type must be a string")
    try:
        return AuditEventType(value.strip().lower())
    except ValueError as exc:
        raise ApprovalValidationError(
            "audit event_type is not supported",
            details={"allowed": tuple(item.value for item in AuditEventType)},
        ) from exc


@dataclass(frozen=True, slots=True)
class ApprovalAuditEvent:
    """Secret-free immutable audit event passed to approval listeners."""

    event_type: AuditEventType
    request_id: str
    occurred_at: datetime
    state: ApprovalState
    version: int
    actor: str | None = None
    details: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "event_type", _coerce_audit_event_type(self.event_type))
        object.__setattr__(
            self,
            "request_id",
            validate_identifier(self.request_id, field_name="audit.request_id"),
        )
        object.__setattr__(
            self,
            "occurred_at",
            ensure_utc(self.occurred_at, field_name="audit.occurred_at"),
        )
        object.__setattr__(self, "state", _coerce_state(self.state))
        if isinstance(self.version, bool) or not isinstance(self.version, int) or self.version < 1:
            raise ApprovalValidationError("audit.version must be a positive integer")
        object.__setattr__(
            self,
            "actor",
            _validate_optional_identifier(self.actor, field_name="audit.actor"),
        )
        object.__setattr__(self, "details", sanitize_payload_summary(self.details))

    @property
    def metadata(self) -> Mapping[str, Any]:
        """Alias for audit event details."""

        return self.details

    def to_dict(self) -> dict[str, Any]:
        """Serialize the audit event to JSON-compatible primitives."""

        return {
            "event_type": self.event_type.value,
            "request_id": self.request_id,
            "occurred_at": format_utc(self.occurred_at),
            "state": self.state.value,
            "version": self.version,
            "actor": self.actor,
            "details": thaw_payload_summary(self.details),
        }


@dataclass(frozen=True, slots=True)
class ApprovalStats:
    """Aggregate approval counts and median decision latency."""

    total: int
    counts_by_state: Mapping[ApprovalState, int]
    median_decision_latency_seconds: float | None

    def __post_init__(self) -> None:
        if isinstance(self.total, bool) or not isinstance(self.total, int) or self.total < 0:
            raise ApprovalValidationError("stats.total must be non-negative")
        if not isinstance(self.counts_by_state, Mapping):
            raise ApprovalValidationError("stats.counts_by_state must be a mapping")
        normalized_counts: dict[ApprovalState, int] = {}
        for state in ApprovalState:
            count = self.counts_by_state.get(state, 0)
            if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                raise ApprovalValidationError("stats counts must be non-negative integers")
            normalized_counts[state] = count
        object.__setattr__(self, "counts_by_state", MappingProxyType(normalized_counts))
        if self.median_decision_latency_seconds is not None:
            if (
                isinstance(self.median_decision_latency_seconds, bool)
                or not isinstance(self.median_decision_latency_seconds, (int, float))
                or not math.isfinite(float(self.median_decision_latency_seconds))
                or self.median_decision_latency_seconds < 0
            ):
                raise ApprovalValidationError("stats latency must be a non-negative finite number")
            object.__setattr__(
                self,
                "median_decision_latency_seconds",
                float(self.median_decision_latency_seconds),
            )

    @property
    def counts(self) -> Mapping[ApprovalState, int]:
        """Alias for counts by state."""

        return self.counts_by_state

    @property
    def median_decision_latency(self) -> timedelta | None:
        """Return median decision latency as a timedelta."""

        if self.median_decision_latency_seconds is None:
            return None
        return timedelta(seconds=self.median_decision_latency_seconds)

    def to_dict(self) -> dict[str, Any]:
        """Serialize statistics to JSON-compatible primitives."""

        return {
            "total": self.total,
            "counts_by_state": {state.value: count for state, count in self.counts_by_state.items()},
            "median_decision_latency_seconds": self.median_decision_latency_seconds,
        }


@dataclass(frozen=True, slots=True)
class ApprovalPage:
    """Immutable pagination result for approval list queries."""

    items: tuple[ApprovalRequest, ...]
    total: int
    offset: int
    limit: int

    def __post_init__(self) -> None:
        if any(
            isinstance(value, bool) or not isinstance(value, int)
            for value in (self.total, self.offset, self.limit)
        ) or self.total < 0 or self.offset < 0 or self.limit < 1:
            raise ApprovalValidationError("page bounds must be non-negative and limit positive")
        items = tuple(self.items)
        if any(not isinstance(item, ApprovalRequest) for item in items):
            raise ApprovalValidationError("page items must contain ApprovalRequest objects")
        object.__setattr__(self, "items", items)

    @property
    def has_more(self) -> bool:
        """Return whether another page follows this one."""

        return self.offset + len(self.items) < self.total

    @property
    def next_offset(self) -> int | None:
        """Return the next offset when another page exists."""

        return self.offset + len(self.items) if self.has_more else None


PolicyType = ApprovalPolicyKind
PolicyKind = ApprovalPolicyKind
RequestState = ApprovalState
ApprovalStatus = ApprovalState
DecisionVerdict = Verdict
ApprovalVerdict = Verdict
ApprovalAuditEventType = AuditEventType


__all__ = [
    "MAX_APPROVERS",
    "MAX_CHANNEL_LENGTH",
    "MAX_COMMENT_LENGTH",
    "MAX_DESCRIPTION_LENGTH",
    "MAX_IDEMPOTENCY_KEY_LENGTH",
    "MAX_IDENTIFIER_LENGTH",
    "MAX_PAYLOAD_DEPTH",
    "MAX_PAYLOAD_ITEMS",
    "MAX_PAYLOAD_KEY_LENGTH",
    "MAX_PAYLOAD_STRING_LENGTH",
    "MAX_PAYLOAD_SUMMARY_BYTES",
    "MAX_TITLE_LENGTH",
    "REDACTED_VALUE",
    "ApprovalAuditEvent",
    "ApprovalAuditEventType",
    "ApprovalPage",
    "ApprovalPolicy",
    "ApprovalPolicyKind",
    "ApprovalRequest",
    "ApprovalState",
    "ApprovalStats",
    "ApprovalStatus",
    "ApprovalVerdict",
    "AuditEventType",
    "Decision",
    "DecisionVerdict",
    "EscalationRecord",
    "PolicyType",
    "PolicyKind",
    "ReminderRecord",
    "RequestState",
    "Verdict",
    "approvals_needed",
    "ensure_utc",
    "evaluate_outcome",
    "format_utc",
    "sanitize_payload_summary",
    "thaw_payload_summary",
    "utc_now",
    "validate_identifier",
]
