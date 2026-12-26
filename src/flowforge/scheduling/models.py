"""Immutable scheduling value objects."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from ..domain.errors import ValidationError
from .cron import CronExpression


class MisfirePolicy(StrEnum):
    """Behavior when a scheduled trigger misses one or more run times."""

    SKIP = "skip"
    FIRE_ONCE = "fire_once"
    FIRE_ALL = "fire_all"


def _validate_text(value: object, *, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(
            f"Schedule.{field_name} must be a non-empty string",
            details={
                "field": field_name,
                "value_type": type(value).__name__,
            },
        )
    return value


@dataclass(frozen=True, slots=True)
class Schedule:
    """Immutable schedule definition for a workflow.

    ``timezone`` stores only the timezone name as a string; it is not converted
    to a timezone object by this value model.
    """

    schedule_id: str
    workflow_id: str
    cron: CronExpression
    timezone: str = "UTC"
    enabled: bool = True
    misfire_policy: MisfirePolicy = MisfirePolicy.SKIP
    max_concurrent: int = 1

    def __post_init__(self) -> None:
        _validate_text(self.schedule_id, field_name="schedule_id")
        _validate_text(self.workflow_id, field_name="workflow_id")
        _validate_text(self.timezone, field_name="timezone")

        cron = self.cron
        if isinstance(cron, str):
            cron = CronExpression.parse(cron)
        elif not isinstance(cron, CronExpression):
            raise ValidationError(
                "Schedule.cron must be a CronExpression or cron expression string",
                details={"field": "cron", "value_type": type(cron).__name__},
            )
        object.__setattr__(self, "cron", cron)

        if not isinstance(self.enabled, bool):
            raise ValidationError(
                "Schedule.enabled must be a boolean",
                details={"field": "enabled", "value_type": type(self.enabled).__name__},
            )

        policy = self.misfire_policy
        if not isinstance(policy, MisfirePolicy):
            if isinstance(policy, str):
                try:
                    policy = MisfirePolicy(policy)
                except ValueError as exc:
                    raise ValidationError(
                        "Schedule.misfire_policy must be one of: skip, fire_once, fire_all",
                        details={"field": "misfire_policy", "value": policy},
                    ) from exc
            else:
                raise ValidationError(
                    "Schedule.misfire_policy must be a MisfirePolicy or policy string",
                    details={
                        "field": "misfire_policy",
                        "value_type": type(policy).__name__,
                    },
                )
        object.__setattr__(self, "misfire_policy", policy)

        if (
            isinstance(self.max_concurrent, bool)
            or not isinstance(self.max_concurrent, int)
            or self.max_concurrent < 1
        ):
            raise ValidationError(
                "Schedule.max_concurrent must be a positive integer",
                details={
                    "field": "max_concurrent",
                    "value": repr(self.max_concurrent),
                },
            )

    @property
    def cron_expression(self) -> CronExpression:
        """Return the parsed cron expression backing this schedule."""

        return self.cron
