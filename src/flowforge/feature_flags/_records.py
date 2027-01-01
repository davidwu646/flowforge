"""Immutable service records for feature flag statistics and change history."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from types import MappingProxyType
from typing import Any

from ._validation import MAX_DESCRIPTION_LENGTH, ensure_utc, parse_utc, validate_text
from .errors import FlagStateError

_ACTION_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_MAX_ACTOR_LENGTH = 256
_MAX_SUMMARY_LENGTH = 2_000


@dataclass(frozen=True, slots=True)
class ChangeEntry:
    """One who/when/what record in the feature flag change history."""

    timestamp: datetime
    actor: str
    action: str
    flag_key: str
    summary: str

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "timestamp",
            ensure_utc(self.timestamp, field_name="ChangeEntry.timestamp"),
        )
        actor = validate_text(
            self.actor,
            field_name="ChangeEntry.actor",
            max_length=_MAX_ACTOR_LENGTH,
        )
        if not isinstance(self.action, str) or _ACTION_PATTERN.fullmatch(self.action) is None:
            raise FlagStateError(
                f"Invalid change action {self.action!r}",
                reason="invalid_history_action",
                field="history.action",
            )
        summary = validate_text(
            self.summary,
            field_name="ChangeEntry.summary",
            max_length=min(_MAX_SUMMARY_LENGTH, MAX_DESCRIPTION_LENGTH),
        )
        object.__setattr__(self, "actor", actor)
        object.__setattr__(self, "summary", summary)

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp": self.timestamp.isoformat(),
            "actor": self.actor,
            "action": self.action,
            "flag_key": self.flag_key,
            "summary": self.summary,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ChangeEntry:
        if not isinstance(raw, Mapping):
            raise FlagStateError("History entry must be an object", reason="invalid_history")
        allowed = {"timestamp", "actor", "action", "flag_key", "summary"}
        unknown = sorted(set(raw) - allowed)
        if unknown:
            raise FlagStateError(
                f"Unknown history field {unknown[0]!r}",
                reason="unknown_field",
                field="history",
            )
        try:
            timestamp = parse_utc(raw.get("timestamp"), field_name="history.timestamp")
            return cls(
                timestamp=timestamp,
                actor=raw.get("actor"),  # type: ignore[arg-type]
                action=raw.get("action"),  # type: ignore[arg-type]
                flag_key=raw.get("flag_key"),  # type: ignore[arg-type]
                summary=raw.get("summary"),  # type: ignore[arg-type]
            )
        except FlagStateError:
            raise
        except Exception as exc:
            raise FlagStateError(
                f"Invalid history entry: {exc}",
                reason="invalid_history",
                field="history",
            ) from exc


def _freeze_counts(counts: Mapping[str, int]) -> Mapping[str, int]:
    return MappingProxyType(dict(sorted(counts.items())))


def _validate_counts(raw: object, *, field_name: str) -> dict[str, int]:
    if not isinstance(raw, Mapping):
        raise FlagStateError(
            f"{field_name} must be a mapping",
            reason="invalid_stats",
            field="stats",
        )
    counts: dict[str, int] = {}
    for key, value in raw.items():
        if not isinstance(key, str):
            raise FlagStateError(
                f"{field_name} keys must be strings",
                reason="invalid_stats",
                field="stats",
            )
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise FlagStateError(
                f"{field_name} values must be non-negative integers",
                reason="invalid_stats",
                field="stats",
            )
        counts[key] = value
    return counts


class FlagStats(Mapping[str, Any]):
    """Immutable snapshot of evaluation counters and flag metadata."""

    __slots__ = (
        "evaluations",
        "by_flag",
        "by_variant",
        "by_reason",
        "flag_count",
        "history_entries",
    )

    def __init__(
        self,
        *,
        evaluations: int = 0,
        by_flag: Mapping[str, int] | None = None,
        by_variant: Mapping[str, int] | None = None,
        by_reason: Mapping[str, int] | None = None,
        flag_count: int = 0,
        history_entries: int = 0,
    ) -> None:
        if (
            isinstance(evaluations, bool)
            or not isinstance(evaluations, int)
            or evaluations < 0
            or isinstance(flag_count, bool)
            or not isinstance(flag_count, int)
            or flag_count < 0
            or isinstance(history_entries, bool)
            or not isinstance(history_entries, int)
            or history_entries < 0
        ):
            raise FlagStateError("Stats counts must be non-negative integers", reason="invalid_stats")
        object.__setattr__(self, "evaluations", evaluations)
        object.__setattr__(self, "by_flag", _freeze_counts(by_flag or {}))
        object.__setattr__(self, "by_variant", _freeze_counts(by_variant or {}))
        object.__setattr__(self, "by_reason", _freeze_counts(by_reason or {}))
        object.__setattr__(self, "flag_count", flag_count)
        object.__setattr__(self, "history_entries", history_entries)

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("FlagStats is immutable")

    @property
    def total(self) -> int:
        return self.evaluations

    @property
    def flags(self) -> int:
        return self.flag_count

    @property
    def history_size(self) -> int:
        return self.history_entries

    def to_dict(self) -> dict[str, Any]:
        return {
            "evaluations": self.evaluations,
            "total": self.evaluations,
            "by_flag": dict(self.by_flag),
            "by_variant": dict(self.by_variant),
            "by_reason": dict(self.by_reason),
            "flag_count": self.flag_count,
            "flags": self.flag_count,
            "history_entries": self.history_entries,
            "history_size": self.history_entries,
        }

    def __getitem__(self, key: str) -> Any:
        return self.to_dict()[key]

    def __iter__(self):
        return iter(self.to_dict())

    def __len__(self) -> int:
        return len(self.to_dict())

    def __repr__(self) -> str:
        return (
            "FlagStats("
            f"evaluations={self.evaluations}, "
            f"by_flag={dict(self.by_flag)!r}, "
            f"by_variant={dict(self.by_variant)!r}, "
            f"by_reason={dict(self.by_reason)!r}, "
            f"flag_count={self.flag_count}, "
            f"history_entries={self.history_entries})"
        )


__all__ = ["ChangeEntry", "FlagStats"]
