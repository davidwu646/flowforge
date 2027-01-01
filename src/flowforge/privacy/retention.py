"""Retention policies, boundary evaluation, grace periods, and legal holds."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

from ._common import ensure_utc, format_utc, require_text, utc_now
from .errors import InvalidPolicyError, PrivacyValidationError, UnknownCategoryError

RetentionClock = Callable[[], datetime]


class RetentionAction(StrEnum):
    """Action to take when a record's retention period has elapsed."""

    DELETE = "delete"
    ANONYMIZE = "anonymize"
    ARCHIVE = "archive"


@dataclass(frozen=True, slots=True)
class RetentionPolicy:
    """Retention configuration for one data category."""

    category: str
    max_age_days: int
    action: RetentionAction
    legal_hold: bool = False
    grace_period_days: int = 0
    review_interval_days: int = 30

    def __post_init__(self) -> None:
        if not isinstance(self.category, str) or not self.category.strip():
            raise InvalidPolicyError(
                "RetentionPolicy.category must be a non-empty string",
                field="category",
                value=self.category,
            )
        if (
            isinstance(self.max_age_days, bool)
            or not isinstance(self.max_age_days, int)
            or self.max_age_days < 0
        ):
            raise InvalidPolicyError(
                "RetentionPolicy.max_age_days must be a non-negative integer",
                field="max_age_days",
                value=self.max_age_days,
                category=self.category,
            )
        if (
            isinstance(self.grace_period_days, bool)
            or not isinstance(self.grace_period_days, int)
            or self.grace_period_days < 0
        ):
            raise InvalidPolicyError(
                "RetentionPolicy.grace_period_days must be a non-negative integer",
                field="grace_period_days",
                value=self.grace_period_days,
                category=self.category,
            )
        if (
            isinstance(self.review_interval_days, bool)
            or not isinstance(self.review_interval_days, int)
            or self.review_interval_days <= 0
        ):
            raise InvalidPolicyError(
                "RetentionPolicy.review_interval_days must be a positive integer",
                field="review_interval_days",
                value=self.review_interval_days,
                category=self.category,
            )
        if not isinstance(self.legal_hold, bool):
            raise InvalidPolicyError(
                "RetentionPolicy.legal_hold must be a boolean",
                field="legal_hold",
                value=self.legal_hold,
                category=self.category,
            )
        if isinstance(self.action, RetentionAction):
            action = self.action
        else:
            try:
                action = RetentionAction(self.action)
            except (TypeError, ValueError) as exc:
                raise InvalidPolicyError(
                    "RetentionPolicy.action must be delete, anonymize, or archive",
                    field="action",
                    value=self.action,
                    category=self.category,
                ) from exc
            object.__setattr__(self, "action", action)

    def expires_at(self, created_at: datetime) -> datetime:
        """Return the timestamp when the retention period ends."""

        created = ensure_utc(created_at, field_name="created_at")
        return created + timedelta(days=self.max_age_days)

    def grace_until(self, created_at: datetime) -> datetime:
        """Return the timestamp when the post-expiry grace period ends."""

        return self.expires_at(created_at) + timedelta(days=self.grace_period_days)

    def next_review_at(self, now: datetime) -> datetime:
        """Return the next periodic review time for a held record."""

        normalized = ensure_utc(now, field_name="now")
        return normalized + timedelta(days=self.review_interval_days)

    @property
    def grace_days(self) -> int:
        """Alias for :attr:`grace_period_days`."""

        return self.grace_period_days

    def to_dict(self) -> dict[str, Any]:
        """Serialize the policy to JSON-compatible primitives."""

        return {
            "category": self.category,
            "max_age_days": self.max_age_days,
            "action": self.action.value,
            "legal_hold": self.legal_hold,
            "grace_period_days": self.grace_period_days,
            "review_interval_days": self.review_interval_days,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RetentionPolicy:
        """Deserialize a policy from a state mapping."""

        if not isinstance(data, Mapping):
            raise InvalidPolicyError(
                "RetentionPolicy data must be a mapping",
                field="policy",
                value=type(data).__name__,
            )
        for required in ("category", "max_age_days", "action"):
            if required not in data:
                raise InvalidPolicyError(
                    f"RetentionPolicy is missing required field {required!r}",
                    field=required,
                )
        return cls(
            category=data["category"],
            max_age_days=data["max_age_days"],
            action=data["action"],
            legal_hold=data.get("legal_hold", False),
            grace_period_days=data.get("grace_period_days", 0),
            review_interval_days=data.get("review_interval_days", 30),
        )


@dataclass(frozen=True, slots=True)
class RetentionRecord:
    """A record subject to retention evaluation."""

    record_id: str
    category: str
    created_at: datetime
    subject_id: str

    def __post_init__(self) -> None:
        require_text(self.record_id, field_name="record_id")
        require_text(self.category, field_name="category")
        require_text(self.subject_id, field_name="subject_id")
        object.__setattr__(
            self,
            "created_at",
            ensure_utc(self.created_at, field_name="created_at"),
        )


@dataclass(frozen=True, slots=True)
class RetentionDecision:
    """Retention evaluation outcome for one record."""

    record_id: str
    category: str
    subject_id: str
    action: RetentionAction | None
    policy_action: RetentionAction
    due: bool
    reason: str
    created_at: datetime
    expires_at: datetime
    grace_until: datetime
    next_review_at: datetime | None
    legal_hold: bool = False

    @property
    def should_apply(self) -> bool:
        """Whether the configured action should be applied now."""

        return self.due

    @property
    def is_due(self) -> bool:
        """Alias for :attr:`due`."""

        return self.due

    def to_dict(self) -> dict[str, Any]:
        """Serialize the decision to JSON-compatible primitives."""

        return {
            "record_id": self.record_id,
            "category": self.category,
            "subject_id": self.subject_id,
            "action": None if self.action is None else self.action.value,
            "policy_action": self.policy_action.value,
            "due": self.due,
            "reason": self.reason,
            "created_at": format_utc(self.created_at, field_name="created_at"),
            "expires_at": format_utc(self.expires_at, field_name="expires_at"),
            "grace_until": format_utc(self.grace_until, field_name="grace_until"),
            "next_review_at": (
                None
                if self.next_review_at is None
                else format_utc(self.next_review_at, field_name="next_review_at")
            ),
            "legal_hold": self.legal_hold,
        }


def _collect_policies(
    policies: Iterable[RetentionPolicy] | Mapping[str, RetentionPolicy] | RetentionPolicy | None,
) -> dict[str, RetentionPolicy]:
    if policies is None:
        return {}
    if isinstance(policies, RetentionPolicy):
        items: list[RetentionPolicy] = [policies]
    elif isinstance(policies, Mapping):
        items = []
        for key, policy in policies.items():
            if not isinstance(key, str) or not key.strip():
                raise InvalidPolicyError(
                    "Retention policy mapping keys must be non-empty category strings",
                    field="category",
                    value=key,
                )
            if not isinstance(policy, RetentionPolicy):
                raise InvalidPolicyError(
                    "Retention policy mapping values must be RetentionPolicy instances",
                    field="policy",
                    value=type(policy).__name__,
                    category=key,
                )
            if key != policy.category:
                raise InvalidPolicyError(
                    "Retention policy mapping key must match policy.category",
                    field="category",
                    value=key,
                    category=policy.category,
                    details={"policy_category": policy.category},
                )
            items.append(policy)
    else:
        try:
            items = list(policies)
        except TypeError as exc:
            raise InvalidPolicyError(
                "policies must be an iterable of RetentionPolicy instances",
                field="policies",
                value=type(policies).__name__,
            ) from exc
    collected: dict[str, RetentionPolicy] = {}
    for policy in items:
        if not isinstance(policy, RetentionPolicy):
            raise InvalidPolicyError(
                "policies must contain only RetentionPolicy instances",
                field="policies",
                value=type(policy).__name__,
            )
        if policy.category in collected:
            raise InvalidPolicyError(
                f"Duplicate retention policy for category {policy.category!r}",
                field="category",
                value=policy.category,
                category=policy.category,
                details={"reason": "duplicate_policy"},
            )
        collected[policy.category] = policy
    return collected


class RetentionEngine:
    """Evaluate records against per-category retention policies."""

    def __init__(
        self,
        policies: Iterable[RetentionPolicy] | Mapping[str, RetentionPolicy] | RetentionPolicy | None = None,
        *,
        clock: RetentionClock | None = None,
    ) -> None:
        if clock is not None and not callable(clock):
            raise PrivacyValidationError(
                "clock must be callable",
                details={"field": "clock", "value_type": type(clock).__name__},
            )
        self._clock: RetentionClock = clock or utc_now
        self._policies = _collect_policies(policies)

    @property
    def policies(self) -> tuple[RetentionPolicy, ...]:
        """Return registered policies in registration order."""

        return tuple(self._policies.values())

    @property
    def categories(self) -> tuple[str, ...]:
        """Return registered data category names."""

        return tuple(self._policies)

    def add_policy(self, policy: RetentionPolicy) -> RetentionPolicy:
        """Register a new retention policy."""

        if not isinstance(policy, RetentionPolicy):
            raise InvalidPolicyError(
                "policy must be a RetentionPolicy",
                field="policy",
                value=type(policy).__name__,
            )
        if policy.category in self._policies:
            raise InvalidPolicyError(
                f"Duplicate retention policy for category {policy.category!r}",
                field="category",
                value=policy.category,
                category=policy.category,
                details={"reason": "duplicate_policy"},
            )
        self._policies[policy.category] = policy
        return policy

    def replace_policies(
        self,
        policies: Iterable[RetentionPolicy] | Mapping[str, RetentionPolicy] | RetentionPolicy | None,
    ) -> None:
        """Atomically replace all retention policies."""

        self._policies = _collect_policies(policies)

    def get_policy(self, category: str) -> RetentionPolicy:
        """Return the policy for *category* or raise :class:`UnknownCategoryError`."""

        require_text(category, field_name="category")
        policy = self._policies.get(category)
        if policy is None:
            raise UnknownCategoryError(
                category,
                operation="get_policy",
                known=self.categories,
            )
        return policy

    def policy_for(self, category: str) -> RetentionPolicy:
        """Alias for :meth:`get_policy`."""

        return self.get_policy(category)

    def _resolve_now(self, now: datetime | None) -> datetime:
        if now is None:
            return ensure_utc(self._clock(), field_name="clock")
        return ensure_utc(now, field_name="now")

    def _coerce_record(self, record: RetentionRecord | Sequence[Any], index: int) -> RetentionRecord:
        if isinstance(record, RetentionRecord):
            return record
        if isinstance(record, (tuple, list)):
            if len(record) != 4:
                raise PrivacyValidationError(
                    "Retention record tuples must contain (id, category, created_at, subject_id)",
                    details={"field": "records", "index": index, "length": len(record)},
                )
            record_id, category, created_at, subject_id = record
            return RetentionRecord(
                record_id=record_id,
                category=category,
                created_at=created_at,
                subject_id=subject_id,
            )
        raise PrivacyValidationError(
            "Retention records must be RetentionRecord instances or 4-tuples",
            details={"field": "records", "index": index, "value_type": type(record).__name__},
        )

    def evaluate(
        self,
        records: Iterable[RetentionRecord | Sequence[Any]],
        now: datetime | None = None,
    ) -> list[RetentionDecision]:
        """Evaluate records and return one decision per input record."""

        current = self._resolve_now(now)
        try:
            iterator = iter(records)
        except TypeError as exc:
            raise PrivacyValidationError(
                "records must be an iterable",
                details={"field": "records", "value_type": type(records).__name__},
            ) from exc
        decisions: list[RetentionDecision] = []
        for index, raw_record in enumerate(iterator):
            record = self._coerce_record(raw_record, index)
            policy = self._policies.get(record.category)
            if policy is None:
                raise UnknownCategoryError(
                    record.category,
                    operation="evaluate",
                    record_id=record.record_id,
                    known=self.categories,
                )
            expires_at = policy.expires_at(record.created_at)
            grace_until = policy.grace_until(record.created_at)
            if policy.legal_hold:
                action: RetentionAction | None = None
                due = False
                reason = "legal_hold"
                next_review_at: datetime | None = policy.next_review_at(current)
            elif current < expires_at:
                action = None
                due = False
                reason = "within_retention"
                next_review_at = expires_at
            elif current < grace_until:
                action = None
                due = False
                reason = "in_grace_period"
                next_review_at = grace_until
            else:
                action = policy.action
                due = True
                reason = "retention_expired"
                next_review_at = None
            decisions.append(
                RetentionDecision(
                    record_id=record.record_id,
                    category=record.category,
                    subject_id=record.subject_id,
                    action=action,
                    policy_action=policy.action,
                    due=due,
                    reason=reason,
                    created_at=record.created_at,
                    expires_at=expires_at,
                    grace_until=grace_until,
                    next_review_at=next_review_at,
                    legal_hold=policy.legal_hold,
                )
            )
        return decisions
