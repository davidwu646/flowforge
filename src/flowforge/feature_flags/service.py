"""In-memory feature flag service with audit history and portable state."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Mapping
from dataclasses import replace
from datetime import datetime
from threading import RLock
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from ._records import ChangeEntry, FlagStats
from ._state import STATE_FORMAT, STATE_SCHEMA_VERSION, build_state, parse_state
from ._validation import ensure_utc, utc_now
from .errors import (
    DuplicateFlagError,
    FlagError,
    FlagStateError,
    FlagValidationError,
    InvalidFlagKeyError,
    UnknownFlagError,
)
from .evaluator import FlagEvaluator, coerce_context
from .models import (
    EvaluationContext,
    EvaluationReason,
    EvaluationResult,
    Flag,
    Variant,
    validate_flag_key,
)

if TYPE_CHECKING:
    from .evaluator import FlagEvaluator as EvaluatorType

DEFAULT_HISTORY_CAP = 1_000
MAX_HISTORY_CAP = 100_000


def _coerce_flag_items(items: object, *, field_name: str) -> tuple[Flag, ...]:
    if isinstance(items, (str, bytes, bytearray)) or not isinstance(items, Iterable):
        raise FlagValidationError(
            f"{field_name} must be an iterable of Flag objects",
            field=field_name,
            reason="invalid_type",
        )
    result: list[Flag] = []
    for index, item in enumerate(items):
        if not isinstance(item, Flag):
            raise FlagValidationError(
                f"{field_name} item at index {index} must be a Flag",
                field=field_name,
                reason="invalid_type",
                details={"value_type": type(item).__name__},
            )
        result.append(item)
    return tuple(result)


def _coerce_optional_tags(tags: object, *, field_name: str = "tags") -> tuple[str, ...]:
    if isinstance(tags, (str, bytes, bytearray)) or not isinstance(tags, Iterable):
        raise FlagValidationError(
            f"{field_name} must be an iterable of strings",
            field=field_name,
            reason="invalid_type",
        )
    return tuple(tags)


class FlagService:
    """Thread-safe in-memory CRUD, evaluation, stats, and state portability."""

    def __init__(
        self,
        flags: Iterable[Flag] | Mapping[str, Flag] | None = None,
        *,
        evaluator: FlagEvaluator | None = None,
        clock: Callable[[], datetime] | None = None,
        history_cap: int = DEFAULT_HISTORY_CAP,
    ) -> None:
        if evaluator is not None and not isinstance(evaluator, FlagEvaluator):
            raise FlagValidationError(
                "evaluator must be a FlagEvaluator",
                field="evaluator",
                reason="invalid_type",
            )
        if clock is not None and not callable(clock):
            raise FlagValidationError(
                "clock must be callable", field="clock", reason="invalid_type"
            )
        if (
            isinstance(history_cap, bool)
            or not isinstance(history_cap, int)
            or not 1 <= history_cap <= MAX_HISTORY_CAP
        ):
            raise FlagValidationError(
                f"history_cap must be an integer between 1 and {MAX_HISTORY_CAP}",
                field="history_cap",
                reason="invalid_history_cap",
            )
        self._evaluator = evaluator if evaluator is not None else FlagEvaluator()
        self._clock = clock
        self._history_cap = history_cap
        self._lock = RLock()
        self._flags: dict[str, Flag] = {}
        self._history: list[ChangeEntry] = []
        self._by_flag: dict[str, int] = {}
        self._by_variant: dict[str, int] = {}
        self._by_reason: dict[str, int] = {}
        if flags is not None:
            if isinstance(flags, Mapping):
                initial = flags.values()
            else:
                initial = flags
            for flag in _coerce_flag_items(initial, field_name="flags"):
                if flag.key in self._flags:
                    raise DuplicateFlagError(flag.key)
                self._flags[flag.key] = flag

    @property
    def history_cap(self) -> int:
        return self._history_cap

    @property
    def evaluator(self) -> FlagEvaluator:
        return self._evaluator

    def now(self) -> datetime:
        raw = self._clock() if self._clock is not None else utc_now()
        return ensure_utc(raw, field_name="clock()")

    def _record(
        self,
        action: str,
        flag_key: str,
        summary: str,
        actor: str,
        *,
        timestamp: datetime | None = None,
    ) -> ChangeEntry:
        entry = ChangeEntry(
            timestamp=timestamp if timestamp is not None else self.now(),
            actor=actor or "system",
            action=action,
            flag_key=flag_key,
            summary=summary,
        )
        self._history.append(entry)
        overflow = len(self._history) - self._history_cap
        if overflow > 0:
            del self._history[:overflow]
        return entry

    def _require(self, key: object, *, operation: str) -> Flag:
        normalized = validate_flag_key(key)
        flag = self._flags.get(normalized)
        if flag is None:
            raise UnknownFlagError(normalized, operation=operation)
        return flag

    def create_flag(self, flag: Flag) -> Flag:
        """Register a validated flag definition."""

        if not isinstance(flag, Flag):
            raise FlagValidationError(
                "create_flag expects a Flag",
                field="flag",
                reason="invalid_type",
                details={"value_type": type(flag).__name__},
            )
        with self._lock:
            if flag.key in self._flags:
                raise DuplicateFlagError(flag.key)
            stored = replace(
                flag,
                created_at=flag.created_at,
                updated_at=flag.updated_at,
            )
            self._flags[flag.key] = stored
            self._record(
                "created",
                flag.key,
                f"Created flag with variants {', '.join(v.name for v in flag.variants)}",
                "system",
            )
            return stored

    create = create_flag
    add_flag = create_flag

    def create_variant_flag(
        self,
        key: str,
        variants: Iterable[Variant] | Mapping[str, object],
        *,
        default_variant: str | None = None,
        description: str = "",
        rules: Iterable[Any] = (),
        rollout: Any = None,
        enabled: bool = True,
        tags: Iterable[str] = (),
        salt: str = "",
    ) -> Flag:
        """Convenience constructor for a Flag from variants and optional fields."""

        if isinstance(variants, (str, bytes, bytearray)) or not isinstance(variants, Iterable):
            raise FlagValidationError(
                "variants must be a mapping or iterable of Variant objects",
                field="variants",
                reason="invalid_type",
            )
        if isinstance(variants, Mapping):
            variant_items = tuple(
                Variant(name=name, value=value)
                for name, value in variants.items()
            )
        else:
            variant_items = tuple(variants)
        if not variant_items:
            raise FlagValidationError(
                "variants must not be empty",
                field="variants",
                reason="empty_variants",
            )
        default = default_variant if default_variant is not None else variant_items[0].name
        now = self.now()
        flag = Flag(
            key=key,
            description=description,
            variants=variant_items,  # type: ignore[arg-type]
            default_variant=default,
            rules=tuple(rules),  # type: ignore[arg-type]
            rollout=rollout,
            enabled=enabled,
            created_at=now,
            updated_at=now,
            tags=_coerce_optional_tags(tags),
            salt=salt,
        )
        return self.create_flag(flag)

    def get_flag(self, key: str) -> Flag:
        """Return a flag or raise :class:`UnknownFlagError`."""

        with self._lock:
            return self._require(key, operation="get")

    get = get_flag

    def find_flag(self, key: str) -> Flag | None:
        """Return a flag or ``None`` if it does not exist."""

        normalized = validate_flag_key(key)
        with self._lock:
            return self._flags.get(normalized)

    find = find_flag

    def list_flags(
        self,
        *,
        tag: str | None = None,
        enabled: bool | None = None,
    ) -> tuple[Flag, ...]:
        """List flags sorted by key with optional tag and enabled filters."""

        if tag is not None and not isinstance(tag, str):
            raise FlagValidationError("tag must be a string", field="tag", reason="invalid_type")
        if enabled is not None and not isinstance(enabled, bool):
            raise FlagValidationError(
                "enabled must be a boolean", field="enabled", reason="invalid_boolean"
            )
        with self._lock:
            flags = [self._flags[key] for key in sorted(self._flags)]
        if tag is not None:
            flags = [flag for flag in flags if tag in flag.tags]
        if enabled is not None:
            flags = [flag for flag in flags if flag.enabled is enabled]
        return tuple(flags)

    list = list_flags

    def list_by_tag(self, tag: str) -> tuple[Flag, ...]:
        """List flags carrying *tag*."""

        return self.list_flags(tag=tag)

    def update_flag(
        self,
        key: str,
        *,
        description: str | None = None,
        variants: Iterable[Variant] | None = None,
        default_variant: str | None = None,
        rules: Iterable[Any] | None = None,
        rollout: Any | None = None,
        clear_rollout: bool = False,
        enabled: bool | None = None,
        tags: Iterable[str] | None = None,
        salt: str | None = None,
        actor: str = "system",
    ) -> Flag:
        """Replace selected fields of an existing flag and record history."""

        if not isinstance(clear_rollout, bool):
            raise FlagValidationError(
                "clear_rollout must be a boolean",
                field="clear_rollout",
                reason="invalid_boolean",
            )
        normalized_tags = None if tags is None else _coerce_optional_tags(tags)
        if clear_rollout and rollout is not None:
            raise FlagValidationError(
                "cannot set rollout and clear_rollout together",
                field="rollout",
                reason="conflicting_rollout_update",
            )
        with self._lock:
            current = self._require(key, operation="update")
            updated = Flag(
                key=current.key,
                description=current.description if description is None else description,
                variants=(
                    current.variants
                    if variants is None
                    else tuple(variants)  # type: ignore[arg-type]
                ),
                default_variant=(
                    current.default_variant if default_variant is None else default_variant
                ),
                rules=current.rules if rules is None else tuple(rules),  # type: ignore[arg-type]
                rollout=None if clear_rollout else (
                    current.rollout if rollout is None else rollout
                ),
                enabled=current.enabled if enabled is None else enabled,
                created_at=current.created_at,
                updated_at=self.now(),
                tags=current.tags if normalized_tags is None else normalized_tags,
                salt=current.salt if salt is None else salt,
            )
            changed = [
                field
                for field in (
                    "description", "variants", "default_variant", "rules",
                    "rollout", "enabled", "tags", "salt",
                )
                if getattr(updated, field) != getattr(current, field)
            ]
            self._flags[current.key] = updated
            self._record(
                "updated",
                current.key,
                "Updated " + (", ".join(changed) if changed else "metadata"),
                actor,
            )
            return updated

    update = update_flag

    def enable_flag(self, key: str, *, actor: str = "system") -> Flag:
        """Enable a flag."""

        return self.set_enabled(key, True, actor=actor)

    enable = enable_flag

    def disable_flag(self, key: str, *, actor: str = "system") -> Flag:
        """Disable a flag."""

        return self.set_enabled(key, False, actor=actor)

    disable = disable_flag

    def set_enabled(self, key: str, enabled: bool, *, actor: str = "system") -> Flag:
        """Set enabled state and record whether anything changed."""

        if not isinstance(enabled, bool):
            raise FlagValidationError(
                "enabled must be a boolean", field="enabled", reason="invalid_boolean"
            )
        with self._lock:
            current = self._require(key, operation="enable" if enabled else "disable")
            if current.enabled is enabled:
                return current
            updated = replace(current, enabled=enabled, updated_at=self.now())
            self._flags[current.key] = updated
            self._record(
                "enabled" if enabled else "disabled",
                current.key,
                f"Flag {'enabled' if enabled else 'disabled'}",
                actor,
            )
            return updated

    def archive_flag(self, key: str, *, actor: str = "system") -> bool:
        """Delete a flag from active state and record the archive event."""

        with self._lock:
            current = self._require(key, operation="archive")
            del self._flags[current.key]
            self._record(
                "archived",
                current.key,
                "Archived and removed flag",
                actor,
            )
            return True

    archive = archive_flag

    def delete_flag(self, key: str, *, actor: str = "system") -> bool:
        """Delete a flag (alias for archival in the in-memory store)."""

        return self.archive_flag(key, actor=actor)

    delete = delete_flag

    def _count_result(self, result: EvaluationResult) -> None:
        self._by_flag[result.flag_key] = self._by_flag.get(result.flag_key, 0) + 1
        variant_key = result.variant if result.variant is not None else "__none__"
        self._by_variant[variant_key] = self._by_variant.get(variant_key, 0) + 1
        reason_key = result.reason.value
        self._by_reason[reason_key] = self._by_reason.get(reason_key, 0) + 1

    def evaluate(
        self,
        key: str,
        context: EvaluationContext | Mapping[str, Any] | None = None,
    ) -> EvaluationResult:
        """Evaluate a flag by key, returning FLAG_NOT_FOUND when absent."""

        normalized = validate_flag_key(key)
        with self._lock:
            flag = self._flags.get(normalized)
        if flag is None:
            result = EvaluationResult.not_found(normalized)
        else:
            result = self._evaluator.evaluate(flag, coerce_context(context))
        with self._lock:
            self._count_result(result)
        return result

    def evaluate_snapshot(
        self,
        snapshot: Mapping[str, Flag],
        key: str,
        context: EvaluationContext | Mapping[str, Any] | None = None,
    ) -> EvaluationResult:
        """Evaluate against an immutable snapshot without locking the service."""

        normalized = validate_flag_key(key)
        flag = snapshot.get(normalized)
        if flag is None:
            return EvaluationResult.not_found(normalized)
        return self._evaluator.evaluate(flag, coerce_context(context))

    def evaluate_all(
        self,
        context: EvaluationContext | Mapping[str, Any] | None = None,
        *,
        snapshot: Mapping[str, Flag] | None = None,
    ) -> dict[str, EvaluationResult]:
        """Evaluate all currently visible flags and update counters."""

        with self._lock:
            flags = (
                dict(snapshot)
                if snapshot is not None
                else {key: self._flags[key] for key in sorted(self._flags)}
            )
        results = self._evaluator.evaluate_all(flags, coerce_context(context))
        if snapshot is None:
            with self._lock:
                for result in results.values():
                    self._count_result(result)
        return results

    def stats(self, flag_key: str | None = None) -> FlagStats:
        """Return immutable aggregate evaluation/flag statistics."""

        with self._lock:
            if flag_key is not None:
                normalized = validate_flag_key(flag_key)
                flag_count = 1 if normalized in self._flags else 0
                by_flag = {normalized: self._by_flag[normalized]} if normalized in self._by_flag else {}
                evaluations = sum(by_flag.values())
            else:
                flag_count = len(self._flags)
                by_flag = dict(self._by_flag)
                evaluations = sum(by_flag.values())
            return FlagStats(
                evaluations=evaluations,
                by_flag=by_flag,
                by_variant=dict(self._by_variant),
                by_reason=dict(self._by_reason),
                flag_count=flag_count,
                history_entries=len(self._history),
            )

    def history(self, flag_key: str | None = None) -> tuple[ChangeEntry, ...]:
        """Return change history in insertion order, optionally filtered."""

        with self._lock:
            entries = tuple(self._history)
        if flag_key is None:
            return entries
        normalized = validate_flag_key(flag_key)
        return tuple(entry for entry in entries if entry.flag_key == normalized)

    def snapshot(self) -> Mapping[str, Flag]:
        """Return an immutable lock-free copy of all flag definitions."""

        with self._lock:
            return MappingProxyType(
                {key: self._flags[key] for key in sorted(self._flags)}
            )

    def export_state(self) -> dict[str, Any]:
        """Export JSON-compatible flags, history, and counters."""

        with self._lock:
            return build_state(self._flags, tuple(self._history), self.stats())

    def export_state_json(self, *, indent: int | None = None) -> str:
        """Serialize exported feature flag state to JSON text."""

        separators = None if indent is not None else (",", ":")
        return json.dumps(
            self.export_state(),
            sort_keys=True,
            ensure_ascii=False,
            allow_nan=False,
            indent=indent,
            separators=separators,
        )

    def import_state(
        self,
        payload: Mapping[str, Any] | str | bytes | bytearray,
        *,
        replace: bool = True,
    ) -> None:
        """Validate and atomically import state produced by ``export_state``."""

        if not isinstance(replace, bool):
            raise FlagValidationError(
                "replace must be a boolean", field="replace", reason="invalid_boolean"
            )
        flags, history, stats = parse_state(payload)
        with self._lock:
            if replace:
                combined = dict(flags)
                combined_history = history
            else:
                combined = dict(self._flags)
                for key, flag in flags.items():
                    if key in combined:
                        raise FlagStateError(
                            f"Flag {key!r} already exists",
                            reason="duplicate_flag",
                            field="flags",
                        )
                    combined[key] = flag
                combined_history = tuple(self._history) + history
            capped_history = combined_history[-self._history_cap:]
            self._flags = combined
            self._history = list(capped_history)
            self._by_flag = dict(stats["by_flag"])
            self._by_variant = dict(stats["by_variant"])
            self._by_reason = dict(stats["by_reason"])


__all__ = [
    "DEFAULT_HISTORY_CAP",
    "MAX_HISTORY_CAP",
    "FlagService",
]
