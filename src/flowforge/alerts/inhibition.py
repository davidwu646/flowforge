"""Alert inhibition rules based on source/target matchers and equal labels."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from .errors import AlertInhibitionError, AlertValidationError
from .models import (
    Alert,
    ClockLike,
    validate_text,
)
from .routing import LabelMatcher, coerce_matchers, matchers_match


@dataclass(frozen=True, slots=True)
class InhibitionRule:
    """A rule that suppresses targets while a matching source is firing."""

    source_matchers: tuple[LabelMatcher, ...]
    target_matchers: tuple[LabelMatcher, ...]
    equal_labels: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        try:
            source_matchers = coerce_matchers(self.source_matchers)
            target_matchers = coerce_matchers(self.target_matchers)
            if isinstance(self.equal_labels, str) or not isinstance(self.equal_labels, Iterable):
                raise AlertInhibitionError("equal_labels must be an iterable of label names")
            normalized_equal: list[str] = []
            seen: set[str] = set()
            for label in self.equal_labels:
                validated = validate_text(
                    label,
                    field_name="equal label",
                    allow_empty=False,
                    max_length=256,
                )
                if validated not in seen:
                    seen.add(validated)
                    normalized_equal.append(validated)
        except AlertValidationError as exc:
            if isinstance(exc, AlertInhibitionError):
                raise
            raise AlertInhibitionError(exc.message, details=dict(exc.details)) from exc
        object.__setattr__(self, "source_matchers", source_matchers)
        object.__setattr__(self, "target_matchers", target_matchers)
        object.__setattr__(self, "equal_labels", tuple(normalized_equal))

    def equal_labels_match(self, source: Alert, target: Alert) -> bool:
        """Return whether equal labels agree for labels present on the source."""

        for label in self.equal_labels:
            if label in source.labels and target.labels.get(label) != source.labels[label]:
                return False
        return True

    def matches(
        self,
        source: Alert,
        target: Alert,
        *,
        include_acknowledged: bool = False,
    ) -> bool:
        """Return whether this rule inhibits ``target`` because of ``source``."""

        if not isinstance(source, Alert) or not isinstance(target, Alert):
            raise AlertInhibitionError("inhibition rules require Alert instances")
        source_firing = source.is_firing or (include_acknowledged and source.is_acknowledged)
        if not source_firing:
            return False
        if not matchers_match(self.source_matchers, source.labels):
            return False
        if not matchers_match(self.target_matchers, target.labels):
            return False
        return self.equal_labels_match(source, target)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_matchers": [matcher.to_dict() for matcher in self.source_matchers],
            "target_matchers": [matcher.to_dict() for matcher in self.target_matchers],
            "equal_labels": list(self.equal_labels),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> InhibitionRule:
        if not isinstance(payload, Mapping):
            raise AlertInhibitionError("inhibition rule payload must be a mapping")

        def build_matchers(value: object) -> tuple[LabelMatcher, ...]:
            if isinstance(value, Mapping):
                return coerce_matchers(value)
            if isinstance(value, Iterable) and not isinstance(value, (str, bytes, bytearray)):
                return tuple(
                    LabelMatcher.from_dict(item) if isinstance(item, Mapping) else item
                    for item in value
                )
            raise AlertInhibitionError("matchers must be an iterable")

        return cls(
            source_matchers=build_matchers(payload.get("source_matchers", ())),
            target_matchers=build_matchers(payload.get("target_matchers", ())),
            equal_labels=payload.get("equal_labels", ()),
        )


class Inhibition:
    """Evaluate inhibition rules against a collection of firing alerts."""

    def __init__(
        self,
        rules: Iterable[InhibitionRule] | InhibitionRule | None = None,
        *,
        source_matchers: object | None = None,
        target_matchers: object | None = None,
        equal_labels: Iterable[str] = (),
        clock: ClockLike | None = None,
        include_acknowledged: bool = False,
    ) -> None:
        del clock
        self._include_acknowledged = include_acknowledged
        normalized: list[InhibitionRule] = []
        if rules is not None:
            if source_matchers is not None or target_matchers is not None or equal_labels:
                raise AlertInhibitionError(
                    "supply either rules or inline source/target matchers, not both"
                )
            if isinstance(rules, InhibitionRule):
                normalized.append(rules)
            elif isinstance(rules, Iterable) and not isinstance(rules, (str, bytes, bytearray)):
                normalized.extend(rules)
            else:
                raise AlertInhibitionError("rules must be an iterable of InhibitionRule objects")
        elif source_matchers is not None or target_matchers is not None:
            normalized.append(
                InhibitionRule(
                    source_matchers=coerce_matchers(source_matchers),
                    target_matchers=coerce_matchers(target_matchers),
                    equal_labels=tuple(equal_labels),
                )
            )
        if not all(isinstance(rule, InhibitionRule) for rule in normalized):
            raise AlertInhibitionError("every inhibition rule must be an InhibitionRule")
        self._rules: list[InhibitionRule] = normalized

    @property
    def rules(self) -> tuple[InhibitionRule, ...]:
        return tuple(self._rules)

    def add_rule(self, rule: InhibitionRule) -> None:
        if not isinstance(rule, InhibitionRule):
            raise AlertInhibitionError("rule must be an InhibitionRule")
        self._rules.append(rule)

    def remove_rule(self, rule: InhibitionRule) -> bool:
        try:
            self._rules.remove(rule)
        except ValueError:
            return False
        return True

    def clear(self) -> None:
        self._rules.clear()

    def matching_rules(self, source: Alert, target: Alert) -> tuple[InhibitionRule, ...]:
        """Return rules that inhibit ``target`` due to ``source``."""

        if not isinstance(source, Alert) or not isinstance(target, Alert):
            raise AlertInhibitionError("inhibition evaluation requires Alert instances")
        return tuple(
            rule
            for rule in self._rules
            if rule.matches(source, target, include_acknowledged=self._include_acknowledged)
        )

    def _coerce_sources(self, sources: Alert | Iterable[Alert]) -> tuple[Alert, ...]:
        if isinstance(sources, Alert):
            return (sources,)
        if isinstance(sources, Iterable) and not isinstance(sources, (str, bytes, bytearray)):
            normalized = tuple(sources)
        else:
            raise AlertInhibitionError("sources must be an Alert or iterable of alerts")
        if not all(isinstance(source, Alert) for source in normalized):
            raise AlertInhibitionError("every source must be an Alert")
        return normalized

    def inhibited_by(
        self,
        target: Alert,
        sources: Alert | Iterable[Alert],
        *,
        exclude_self: bool = True,
    ) -> tuple[Alert, ...]:
        """Return source alerts that currently inhibit ``target``."""

        if not isinstance(target, Alert):
            raise AlertInhibitionError("target must be an Alert")
        if not target.is_active:
            return ()
        result: list[Alert] = []
        for source in self._coerce_sources(sources):
            if exclude_self and (source is target or source.fingerprint == target.fingerprint):
                continue
            if any(
                rule.matches(source, target, include_acknowledged=self._include_acknowledged)
                for rule in self._rules
            ):
                result.append(source)
        return tuple(result)

    def is_inhibited(
        self,
        target: Alert,
        sources: Alert | Iterable[Alert],
        *,
        exclude_self: bool = True,
    ) -> bool:
        """Return whether any supplied firing source inhibits ``target``."""

        return bool(self.inhibited_by(target, sources, exclude_self=exclude_self))

    def suppressed(
        self,
        target: Alert,
        sources: Alert | Iterable[Alert],
        *,
        exclude_self: bool = True,
    ) -> bool:
        return self.is_inhibited(target, sources, exclude_self=exclude_self)

    def filter_alerts(self, alerts: Iterable[Alert]) -> tuple[Alert, ...]:
        """Remove active alerts inhibited by another alert in the collection."""

        normalized = self._coerce_sources(alerts)
        return tuple(
            alert
            for alert in normalized
            if not self.is_inhibited(alert, normalized, exclude_self=True)
        )


InhibitionManager = Inhibition
Inhibitor = Inhibition


__all__ = [
    "Inhibition",
    "InhibitionManager",
    "InhibitionRule",
    "Inhibitor",
]
