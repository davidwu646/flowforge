"""Label-based alert routing with nested route trees and continue semantics."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from .errors import AlertMatcherError, AlertRoutingError, AlertValidationError
from .models import (
    MAX_LABEL_NAME_LENGTH,
    MAX_LABEL_VALUE_LENGTH,
    Alert,
    validate_text,
)


class MatcherOperator(StrEnum):
    """Supported label matcher operators."""

    EQUAL = "="
    NOT_EQUAL = "!="
    REGEX = "=~"
    NOT_REGEX = "!~"


MatcherOp = MatcherOperator
_OPERATOR_ALIASES: dict[str, MatcherOperator] = {
    "=": MatcherOperator.EQUAL,
    "==": MatcherOperator.EQUAL,
    "eq": MatcherOperator.EQUAL,
    "equal": MatcherOperator.EQUAL,
    "!=": MatcherOperator.NOT_EQUAL,
    "<>": MatcherOperator.NOT_EQUAL,
    "ne": MatcherOperator.NOT_EQUAL,
    "neq": MatcherOperator.NOT_EQUAL,
    "not_equal": MatcherOperator.NOT_EQUAL,
    "=~": MatcherOperator.REGEX,
    "re": MatcherOperator.REGEX,
    "regex": MatcherOperator.REGEX,
    "matches": MatcherOperator.REGEX,
    "!~": MatcherOperator.NOT_REGEX,
    "nre": MatcherOperator.NOT_REGEX,
    "not_regex": MatcherOperator.NOT_REGEX,
    "not_matches": MatcherOperator.NOT_REGEX,
}


def _coerce_operator(value: object) -> MatcherOperator:
    if isinstance(value, MatcherOperator):
        return value
    if isinstance(value, str) and value.strip().lower() in _OPERATOR_ALIASES:
        return _OPERATOR_ALIASES[value.strip().lower()]
    raise AlertMatcherError(
        f"Unsupported matcher operator {value!r}",
        details={"allowed": [member.value for member in MatcherOperator]},
    )


@dataclass(frozen=True, slots=True, init=False)
class LabelMatcher:
    """A label predicate supporting exact, regex, and negative matching."""

    name: str
    value: str
    operator: MatcherOperator
    _pattern: re.Pattern[str] | None = field(default=None, repr=False, compare=False)

    def __init__(
        self,
        name: str,
        value: str,
        operator: MatcherOperator | str = MatcherOperator.EQUAL,
        *,
        op: MatcherOperator | str | None = None,
    ) -> None:
        if op is not None:
            operator = op
        if isinstance(value, str) and isinstance(operator, str):
            value_is_operator = value.strip().lower() in _OPERATOR_ALIASES
            operator_is_operator = operator.strip().lower() in _OPERATOR_ALIASES
            if value_is_operator and not operator_is_operator:
                value, operator = operator, value
        validated_name = validate_text(
            name,
            field_name="matcher name",
            allow_empty=False,
            max_length=MAX_LABEL_NAME_LENGTH,
        )
        validated_value = validate_text(
            value,
            field_name="matcher value",
            max_length=MAX_LABEL_VALUE_LENGTH,
        )
        coerced_operator = _coerce_operator(operator)
        pattern: re.Pattern[str] | None = None
        if coerced_operator in (MatcherOperator.REGEX, MatcherOperator.NOT_REGEX):
            try:
                pattern = re.compile(validated_value)
            except re.error as exc:
                raise AlertMatcherError(
                    f"Invalid regular expression in matcher for {validated_name!r}",
                    details={"name": validated_name, "pattern": validated_value, "error": str(exc)},
                ) from exc
        object.__setattr__(self, "name", validated_name)
        object.__setattr__(self, "value", validated_value)
        object.__setattr__(self, "operator", coerced_operator)
        object.__setattr__(self, "_pattern", pattern)

    @classmethod
    def equal(cls, name: str, value: str) -> LabelMatcher:
        return cls(name, value, MatcherOperator.EQUAL)

    @classmethod
    def not_equal(cls, name: str, value: str) -> LabelMatcher:
        return cls(name, value, MatcherOperator.NOT_EQUAL)

    @classmethod
    def regex(cls, name: str, pattern: str) -> LabelMatcher:
        return cls(name, pattern, MatcherOperator.REGEX)

    @classmethod
    def not_regex(cls, name: str, pattern: str) -> LabelMatcher:
        return cls(name, pattern, MatcherOperator.NOT_REGEX)

    def matches(self, labels: Mapping[str, str]) -> bool:
        """Return whether labels satisfy this matcher."""

        if not isinstance(labels, Mapping):
            raise AlertMatcherError(
                "labels must be a mapping",
                details={"value_type": type(labels).__name__},
            )
        actual = labels.get(self.name, "")
        if self.operator is MatcherOperator.EQUAL:
            return actual == self.value
        if self.operator is MatcherOperator.NOT_EQUAL:
            return actual != self.value
        matched = self._pattern is not None and self._pattern.fullmatch(actual) is not None
        if self.operator is MatcherOperator.REGEX:
            return matched
        return not matched

    def matches_alert(self, alert: Alert) -> bool:
        return self.matches(alert.labels)

    def to_dict(self) -> dict[str, str]:
        return {"name": self.name, "operator": self.operator.value, "value": self.value}

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> LabelMatcher:
        if not isinstance(payload, Mapping):
            raise AlertMatcherError("matcher payload must be a mapping")
        if "name" not in payload or "value" not in payload:
            raise AlertMatcherError("matcher payload requires name and value")
        return cls(
            payload["name"],
            payload["value"],
            payload.get("operator", payload.get("op", MatcherOperator.EQUAL)),
        )

    def __str__(self) -> str:
        return f"{self.name}{self.operator.value}{self.value!r}"


def coerce_matcher(value: object) -> LabelMatcher:
    """Coerce a matcher object, mapping, or tuple into :class:`LabelMatcher`."""

    if isinstance(value, LabelMatcher):
        return value
    if isinstance(value, Mapping):
        if len(value) != 1:
            raise AlertMatcherError("a matcher mapping must contain exactly one label")
        name, matcher_value = next(iter(value.items()))
        return LabelMatcher(name, matcher_value)
    if isinstance(value, (tuple, list)):
        if len(value) == 2:
            return LabelMatcher(value[0], value[1])
        if len(value) == 3:
            first, second, third = value
            if isinstance(second, str) and second.strip().lower() in _OPERATOR_ALIASES:
                return LabelMatcher(first, third, second)
            return LabelMatcher(first, second, third)
    raise AlertMatcherError(
        "matcher must be a LabelMatcher, mapping, or 2/3-item tuple",
        details={"value_type": type(value).__name__},
    )


def coerce_matchers(values: object | None) -> tuple[LabelMatcher, ...]:
    """Normalize matcher collections into an immutable tuple."""

    if values is None:
        return ()
    if isinstance(values, LabelMatcher):
        return (values,)
    if isinstance(values, Mapping):
        return tuple(
            LabelMatcher(name, value)
            for name, value in sorted(values.items(), key=lambda item: str(item[0]))
        )
    if isinstance(values, (str, bytes, bytearray)):
        raise AlertMatcherError("matchers must be a collection, not a string")
    if isinstance(values, (tuple, list)) and len(values) in (2, 3) and all(
        isinstance(item, str) for item in values
    ):
        return (coerce_matcher(values),)
    if not isinstance(values, Iterable):
        raise AlertMatcherError(
            "matchers must be iterable",
            details={"value_type": type(values).__name__},
        )
    return tuple(coerce_matcher(item) for item in values)


def matchers_match(matchers: Iterable[LabelMatcher], labels: Mapping[str, str]) -> bool:
    """Return whether every matcher matches the supplied labels."""

    return all(matcher.matches(labels) for matcher in matchers)


@dataclass(frozen=True, slots=True, init=False)
class Route:
    """An immutable routing node with matchers, receiver, and child routes."""

    receiver: str
    matchers: tuple[LabelMatcher, ...]
    routes: tuple[Route, ...]
    continue_matching: bool

    def __init__(
        self,
        receiver: str,
        matchers: object | None = None,
        routes: Iterable[Route] | Route | None = None,
        continue_matching: bool = False,
        *,
        continue_: bool | None = None,
        **options: Any,
    ) -> None:
        if "continue" in options:
            if continue_ is not None:
                raise AlertRoutingError("specify only one of continue and continue_")
            continue_ = options.pop("continue")
        if options:
            raise AlertRoutingError(
                "unsupported Route options",
                details={"options": sorted(options)},
            )
        if continue_ is not None:
            continue_matching = continue_
        if not isinstance(continue_matching, bool):
            raise AlertRoutingError("continue_matching must be a bool")
        try:
            validated_receiver = validate_text(
                receiver,
                field_name="receiver",
                allow_empty=False,
                max_length=256,
            )
        except AlertValidationError as exc:
            raise AlertRoutingError("route receiver is invalid", details=dict(exc.details)) from exc
        normalized_matchers = coerce_matchers(matchers)
        if routes is None:
            normalized_routes: tuple[Route, ...] = ()
        elif isinstance(routes, Route):
            normalized_routes = (routes,)
        elif isinstance(routes, Iterable) and not isinstance(routes, (str, bytes, bytearray)):
            normalized_routes = tuple(routes)
        else:
            raise AlertRoutingError(
                "routes must be an iterable of Route objects",
                details={"value_type": type(routes).__name__},
            )
        if not all(isinstance(route, Route) for route in normalized_routes):
            raise AlertRoutingError("every child route must be a Route instance")
        object.__setattr__(self, "receiver", validated_receiver)
        object.__setattr__(self, "matchers", normalized_matchers)
        object.__setattr__(self, "routes", normalized_routes)
        object.__setattr__(self, "continue_matching", continue_matching)

    @property
    def continue_(self) -> bool:
        """Alias for the ``continue_matching`` flag."""

        return self.continue_matching

    def matches(self, labels: Mapping[str, str]) -> bool:
        """Return whether all matchers on this route match the labels."""

        return matchers_match(self.matchers, labels)

    def matches_alert(self, alert: Alert) -> bool:
        return self.matches(alert.labels)

    def to_dict(self) -> dict[str, Any]:
        return {
            "receiver": self.receiver,
            "matchers": [matcher.to_dict() for matcher in self.matchers],
            "routes": [route.to_dict() for route in self.routes],
            "continue": self.continue_matching,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> Route:
        if not isinstance(payload, Mapping):
            raise AlertRoutingError("route payload must be a mapping")
        if "receiver" not in payload:
            raise AlertRoutingError("route payload requires receiver")
        raw_matchers = payload.get("matchers", ())
        if isinstance(raw_matchers, Mapping):
            matchers = coerce_matchers(raw_matchers)
        elif isinstance(raw_matchers, Iterable) and not isinstance(
            raw_matchers, (str, bytes, bytearray)
        ):
            matchers = tuple(
                LabelMatcher.from_dict(item) if isinstance(item, Mapping) else item
                for item in raw_matchers
            )
        else:
            raise AlertRoutingError("route matchers must be an iterable")
        raw_routes = payload.get("routes", ())
        if not isinstance(raw_routes, Iterable) or isinstance(raw_routes, (str, bytes, bytearray)):
            raise AlertRoutingError("route routes must be an iterable")
        children = tuple(
            cls.from_dict(item) if isinstance(item, Mapping) else item for item in raw_routes
        )
        return cls(
            receiver=payload["receiver"],
            matchers=matchers,
            routes=children,
            continue_matching=bool(payload.get("continue", payload.get("continue_matching", False))),
        )


@dataclass(frozen=True, slots=True)
class RouteMatch:
    """One selected route and its receiver."""

    receiver: str
    route: Route


class Routing:
    """Evaluate a nested route tree for alert labels."""

    def __init__(
        self,
        root: Route | None = None,
        *,
        routes: Iterable[Route] | Route = (),
        receiver: str | None = None,
        matchers: object | None = None,
        continue_matching: bool = False,
    ) -> None:
        if root is not None and (receiver is not None or matchers is not None or routes):
            raise AlertRoutingError(
                "supply either a root route or top-level routes/receiver, not both"
            )
        if root is not None and not isinstance(root, Route):
            raise AlertRoutingError(
                "root must be a Route instance",
                details={"value_type": type(root).__name__},
            )
        if root is None and receiver is not None:
            root = Route(
                receiver,
                matchers=matchers,
                routes=routes,
                continue_matching=continue_matching,
            )
            top_routes = (root,)
        elif root is None:
            if matchers is not None:
                raise AlertRoutingError("top-level matchers require a receiver")
            if isinstance(routes, Route):
                top_routes: tuple[Route, ...] = (routes,)
            elif isinstance(routes, Iterable) and not isinstance(routes, (str, bytes, bytearray)):
                top_routes = tuple(routes)
            else:
                raise AlertRoutingError("routes must be an iterable of Route objects")
            if not all(isinstance(route, Route) for route in top_routes):
                raise AlertRoutingError("every top-level route must be a Route instance")
        else:
            top_routes = (root,)
        self._root = root
        self._top_routes = top_routes

    @property
    def root(self) -> Route | None:
        return self._root

    @property
    def routes(self) -> tuple[Route, ...]:
        return self._top_routes

    def _collect(self, route: Route, labels: Mapping[str, str], results: list[RouteMatch]) -> None:
        child_matched = False
        for child in route.routes:
            if not child.matches(labels):
                continue
            child_matched = True
            self._collect(child, labels, results)
            if not child.continue_matching:
                break
        if not child_matched:
            results.append(RouteMatch(receiver=route.receiver, route=route))

    def match_details(self, target: Mapping[str, str] | Alert) -> tuple[RouteMatch, ...]:
        """Return ordered selected receivers and the leaf routes that selected them."""

        labels = target.labels if isinstance(target, Alert) else target
        if not isinstance(labels, Mapping):
            raise AlertRoutingError(
                "routing target must be a label mapping or Alert",
                details={"value_type": type(target).__name__},
            )
        results: list[RouteMatch] = []
        for top_route in self._top_routes:
            if not top_route.matches(labels):
                continue
            self._collect(top_route, labels, results)
            if not top_route.continue_matching:
                break
        seen_receivers: set[str] = set()
        deduplicated: list[RouteMatch] = []
        for result in results:
            if result.receiver not in seen_receivers:
                seen_receivers.add(result.receiver)
                deduplicated.append(result)
        return tuple(deduplicated)

    def route(self, target: Mapping[str, str] | Alert) -> list[str]:
        """Return the ordered receivers selected for an alert or label mapping."""

        return [detail.receiver for detail in self.match_details(target)]

    def route_alert(self, alert: Alert) -> list[str]:
        return self.route(alert)

    def receivers(self, target: Mapping[str, str] | Alert) -> list[str]:
        return self.route(target)

    def matched_routes(self, target: Mapping[str, str] | Alert) -> tuple[Route, ...]:
        return tuple(detail.route for detail in self.match_details(target))

    def match(self, target: Mapping[str, str] | Alert) -> list[str]:
        return self.route(target)

    def __call__(self, target: Mapping[str, str] | Alert) -> list[str]:
        return self.route(target)


Router = Routing


__all__ = [
    "LabelMatcher",
    "MatcherOp",
    "MatcherOperator",
    "Route",
    "RouteMatch",
    "Router",
    "Routing",
    "coerce_matcher",
    "coerce_matchers",
    "matchers_match",
]
