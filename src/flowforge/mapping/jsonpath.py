"""A bounded, evaluation-free JSONPath-lite parser and evaluator.

The supported syntax is intentionally small: ``$`` root, dotted and bracketed
fields, non-negative and negative indexes, wildcards, recursive descent,
simple ``@.field`` filters, slices, and key/index unions. Expressions are
parsed into immutable dataclasses and interpreted directly; no Python code is
compiled or evaluated.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, TypeAlias

from .errors import (
    PathEvaluationError,
    PathLimitError,
    PathNotFoundError,
    PathSecurityError,
    PathSyntaxError,
)

DEFAULT_MAX_EXPRESSION_LENGTH = 512
DEFAULT_MAX_DEPTH = 64
DEFAULT_MAX_MATCHES = 10_000
DEFAULT_MAX_NODES = 100_000
DEFAULT_MAX_SEGMENTS = 128

_IDENT_PATTERN = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")
_NUMBER_PATTERN = re.compile(
    r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?"
)
_SIGNED_INT_PATTERN = re.compile(r"-?[0-9]+")
_PLAIN_FIELD_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")
_FORBIDDEN_KEYS = frozenset({"__proto__", "constructor", "prototype"})
_MISSING = object()


@dataclass(frozen=True, slots=True)
class PathLimits:
    """Resource limits applied while parsing and evaluating paths."""

    max_expression_length: int = DEFAULT_MAX_EXPRESSION_LENGTH
    max_depth: int = DEFAULT_MAX_DEPTH
    max_matches: int = DEFAULT_MAX_MATCHES
    max_nodes: int = DEFAULT_MAX_NODES
    max_segments: int = DEFAULT_MAX_SEGMENTS

    def __post_init__(self) -> None:
        values = {
            "max_expression_length": self.max_expression_length,
            "max_depth": self.max_depth,
            "max_matches": self.max_matches,
            "max_nodes": self.max_nodes,
            "max_segments": self.max_segments,
        }
        for name, value in values.items():
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"{name} must be a positive integer")


@dataclass(frozen=True, slots=True)
class _Field:
    name: str


@dataclass(frozen=True, slots=True)
class _Index:
    index: int


@dataclass(frozen=True, slots=True)
class _Slice:
    start: int | None
    stop: int | None
    step: int | None


@dataclass(frozen=True, slots=True)
class _Wildcard:
    pass


@dataclass(frozen=True, slots=True)
class _Recursive:
    pass


@dataclass(frozen=True, slots=True)
class _Filter:
    field_path: tuple[str, ...]
    operator: str
    expected: Any


@dataclass(frozen=True, slots=True)
class _Union:
    selectors: tuple[_Field | _Index, ...]


_Selector: TypeAlias = _Field | _Index | _Slice | _Wildcard | _Recursive | _Filter | _Union


@dataclass(frozen=True, slots=True)
class ParsedPath:
    """An immutable compiled JSONPath-lite expression."""

    expression: str
    selectors: tuple[_Selector, ...]


def _is_identifier_char(character: str) -> bool:
    return character.isalnum() or character in "_-"


def is_safe_key(key: str) -> bool:
    """Return whether a mapping key is safe from prototype-pollution writes."""

    if key.lower() in _FORBIDDEN_KEYS:
        return False
    return not (key.startswith("__") and key.endswith("__"))


class _PathParser:
    def __init__(self, expression: str, limits: PathLimits) -> None:
        self.expression = expression
        self.limits = limits
        self.length = len(expression)
        self.position = 0

    def parse(self) -> ParsedPath:
        if self.length == 0:
            self._syntax("JSONPath expression cannot be empty", 0)
        if self.length > self.limits.max_expression_length:
            raise PathLimitError(
                f"JSONPath expression exceeds maximum length {self.limits.max_expression_length}",
                details={
                    "length": self.length,
                    "max_expression_length": self.limits.max_expression_length,
                },
            )
        if self.expression[0] != "$":
            self._syntax("JSONPath expression must start with '$'", 0)
        self.position = 1
        selectors: list[_Selector] = []
        while self.position < self.length:
            start = self.position
            if self.expression.startswith("..", self.position):
                self.position += 2
                selectors.append(_Recursive())
                if self.position >= self.length:
                    self._syntax("recursive descent must be followed by a selector", start)
                if self.expression[self.position] == ".":
                    self._syntax("unexpected '.' after '..'", self.position)
                if self.expression[self.position] == "[":
                    selectors.append(self._parse_bracket())
                else:
                    selectors.append(self._parse_dotted_field())
            elif self.expression[self.position] == ".":
                self.position += 1
                if self.position < self.length and self.expression[self.position] == ".":
                    self._syntax("unexpected '..'", self.position - 1)
                selectors.append(self._parse_dotted_field())
            elif self.expression[self.position] == "[":
                selectors.append(self._parse_bracket())
            else:
                self._syntax(
                    "expected '.', '..', or '[' after path segment",
                    self.position,
                )
            if len(selectors) > self.limits.max_segments:
                raise PathLimitError(
                    f"JSONPath expression exceeds maximum segment count {self.limits.max_segments}",
                    details={"max_segments": self.limits.max_segments},
                )
        return ParsedPath(self.expression, tuple(selectors))

    def _syntax(self, message: str, position: int) -> None:
        raise PathSyntaxError(message, expression=self.expression, position=position)

    def _skip_whitespace(self) -> None:
        while self.position < self.length and self.expression[self.position].isspace():
            self.position += 1

    def _parse_dotted_field(self) -> _Selector:
        start = self.position
        if self.position >= self.length:
            self._syntax("path cannot end with '.'", self.position)
        if self.expression[self.position] == "*":
            self.position += 1
            return _Wildcard()
        match = _IDENT_PATTERN.match(self.expression, self.position)
        if match is None:
            self._syntax("invalid dotted field name", start)
        self.position = match.end()
        return _Field(match.group(0))

    def _parse_bracket(self) -> _Selector:
        opening = self.position
        self.position += 1
        self._skip_whitespace()
        if self.position >= self.length:
            self._syntax("unterminated '['", opening)
        character = self.expression[self.position]
        if character == "*":
            self.position += 1
            self._skip_whitespace()
            self._expect("]")
            return _Wildcard()
        if character in ("'", '"'):
            first = _Field(self._parse_string())
            self._skip_whitespace()
            if self.position < self.length and self.expression[self.position] == ",":
                return self._parse_union(first)
            self._expect("]")
            return first
        if character == "?":
            self.position += 1
            self._skip_whitespace()
            if self._consume_word("exists"):
                self._skip_whitespace()
                self._expect("(")
                self._skip_whitespace()
                field_path = self._parse_filter_operand()
                self._skip_whitespace()
                self._expect(")")
                self._skip_whitespace()
                self._expect("]")
                return _Filter(field_path, "exists", None)
            self._expect("(")
            self._skip_whitespace()
            selector = self._parse_filter()
            self._skip_whitespace()
            self._expect(")")
            self._skip_whitespace()
            self._expect("]")
            return selector
        if character == ":" or character in "-0123456789":
            first_number, had_digits = self._parse_optional_signed_int()
            self._skip_whitespace()
            if self.position < self.length and self.expression[self.position] == ",":
                if not had_digits or first_number is None:
                    self._syntax("union entries must be strings or integers", self.position)
                return self._parse_union(_Index(first_number))
            if self.position < self.length and self.expression[self.position] == ":":
                return self._parse_slice(first_number)
            if not had_digits or first_number is None:
                self._syntax("expected array index or slice", self.position)
            self._expect("]")
            return _Index(first_number)
        self._syntax("unsupported bracket selector", self.position)

    def _parse_union(self, first: _Field | _Index) -> _Union:
        selectors: list[_Field | _Index] = [first]
        expect_fields = isinstance(first, _Field)
        while True:
            self._skip_whitespace()
            self._expect(",")
            self._skip_whitespace()
            if self.position >= self.length:
                self._syntax("unterminated union", self.position)
            character = self.expression[self.position]
            if character in ("'", '"'):
                item: _Field | _Index = _Field(self._parse_string())
            elif character == "-" or character.isdigit():
                value, had_digits = self._parse_optional_signed_int()
                if not had_digits or value is None:
                    self._syntax("union index must be an integer", self.position)
                item = _Index(value)
            else:
                self._syntax("union entries must be strings or integers", self.position)
            if isinstance(item, _Field) is not expect_fields:
                self._syntax("union entries must all be strings or all be integers", self.position)
            selectors.append(item)
            self._skip_whitespace()
            if self.position < self.length and self.expression[self.position] == ",":
                continue
            self._expect("]")
            break
        return _Union(tuple(selectors))

    def _parse_slice(self, start: int | None) -> _Slice:
        self._expect(":")
        stop, _ = self._parse_optional_signed_int()
        self._skip_whitespace()
        step: int | None = None
        if self.position < self.length and self.expression[self.position] == ":":
            self.position += 1
            step_position = self.position
            step, _ = self._parse_optional_signed_int()
            self._skip_whitespace()
        self._expect("]")
        if step == 0:
            self._syntax("slice step cannot be zero", step_position)
        return _Slice(start, stop, step)

    def _parse_optional_signed_int(self) -> tuple[int | None, bool]:
        self._skip_whitespace()
        match = _SIGNED_INT_PATTERN.match(self.expression, self.position)
        if match is None:
            return None, False
        self.position = match.end()
        return int(match.group(0)), True

    def _parse_filter(self) -> _Filter:
        self._skip_whitespace()
        if self._consume_word("exists"):
            self._skip_whitespace()
            if self.position < self.length and self.expression[self.position] == "(":
                self.position += 1
                self._skip_whitespace()
                field_path = self._parse_filter_operand()
                self._skip_whitespace()
                self._expect(")")
            else:
                field_path = self._parse_filter_operand()
            return _Filter(field_path, "exists", None)
        field_path = self._parse_filter_operand()
        self._skip_whitespace()
        if self._consume_word("exists"):
            return _Filter(field_path, "exists", None)
        if self.position < self.length and self.expression[self.position] == ")":
            return _Filter(field_path, "exists", None)
        operator = self._parse_operator()
        self._skip_whitespace()
        expected = self._parse_filter_literal()
        return _Filter(field_path, operator, expected)

    def _parse_filter_operand(self) -> tuple[str, ...]:
        if self.position >= self.length or self.expression[self.position] != "@":
            self._syntax("filter operand must start with '@'", self.position)
        self.position += 1
        path: list[str] = []
        while self.position < self.length:
            character = self.expression[self.position]
            if character == ".":
                self.position += 1
                match = _IDENT_PATTERN.match(self.expression, self.position)
                if match is None:
                    self._syntax("invalid filter field", self.position)
                path.append(match.group(0))
                self.position = match.end()
            elif character == "[":
                self.position += 1
                self._skip_whitespace()
                if self.position >= self.length or self.expression[self.position] not in ("'", '"'):
                    self._syntax("filter bracket lookup requires a quoted key", self.position)
                path.append(self._parse_string())
                self._skip_whitespace()
                self._expect("]")
            else:
                break
        if not path:
            self._syntax("filter operand must select a field", self.position)
        return tuple(path)

    def _consume_word(self, word: str) -> bool:
        if not self.expression.startswith(word, self.position):
            return False
        end = self.position + len(word)
        if end < self.length and _is_identifier_char(self.expression[end]):
            return False
        self.position = end
        return True

    def _parse_operator(self) -> str:
        for operator in ("==", "!=", "<=", ">=", "<", ">"):
            if self.expression.startswith(operator, self.position):
                self.position += len(operator)
                return operator
        self._syntax("expected comparison operator in filter", self.position)
        raise AssertionError("unreachable")

    def _parse_filter_literal(self) -> Any:
        if self.position >= self.length:
            self._syntax("filter comparison requires a literal", self.position)
        character = self.expression[self.position]
        if character in ("'", '"'):
            return self._parse_string()
        for word, value in (("true", True), ("false", False), ("null", None)):
            if self.expression.startswith(word, self.position):
                end = self.position + len(word)
                if end >= self.length or not _is_identifier_char(self.expression[end]):
                    self.position = end
                    return value
        match = _NUMBER_PATTERN.match(self.expression, self.position)
        if match is None:
            self._syntax("filter literal must be a string, number, boolean, or null", self.position)
        token = match.group(0)
        self.position = match.end()
        if "." in token or "e" in token.lower():
            number = float(token)
            if not math.isfinite(number):
                self._syntax("numeric literal must be finite", match.start())
            return number
        return int(token)

    def _parse_string(self) -> str:
        quote = self.expression[self.position]
        opening = self.position
        self.position += 1
        output: list[str] = []
        escapes = {
            "\\": "\\",
            "'": "'",
            '"': '"',
            "/": "/",
            "b": "\b",
            "f": "\f",
            "n": "\n",
            "r": "\r",
            "t": "\t",
        }
        while self.position < self.length:
            character = self.expression[self.position]
            if character == quote:
                self.position += 1
                return "".join(output)
            if character == "\\":
                self.position += 1
                if self.position >= self.length:
                    self._syntax("unterminated escape sequence", self.position)
                escaped = self.expression[self.position]
                if escaped in escapes:
                    output.append(escapes[escaped])
                    self.position += 1
                    continue
                if escaped == "u":
                    output.append(self._parse_unicode_escape())
                    continue
                self._syntax("unsupported string escape", self.position)
            if ord(character) < 0x20:
                self._syntax("control character in quoted key", self.position)
            output.append(character)
            self.position += 1
        self._syntax("unterminated quoted key", opening)
        raise AssertionError("unreachable")

    def _parse_unicode_escape(self) -> str:
        self.position += 1
        if self.position + 4 > self.length:
            self._syntax("incomplete unicode escape", self.position)
        digits = self.expression[self.position : self.position + 4]
        try:
            code_point = int(digits, 16)
        except ValueError:
            self._syntax("invalid unicode escape", self.position)
        self.position += 4
        if 0xD800 <= code_point <= 0xDBFF:
            if not self.expression.startswith("\\u", self.position):
                self._syntax("unpaired high surrogate", self.position)
            low_digits = self.expression[self.position + 2 : self.position + 6]
            try:
                low = int(low_digits, 16)
            except ValueError:
                self._syntax("invalid unicode escape", self.position + 2)
            if not 0xDC00 <= low <= 0xDFFF:
                self._syntax("invalid low surrogate", self.position + 2)
            self.position += 6
            code_point = 0x10000 + ((code_point - 0xD800) << 10) + (low - 0xDC00)
        elif 0xDC00 <= code_point <= 0xDFFF:
            self._syntax("unpaired low surrogate", self.position - 4)
        return chr(code_point)

    def _expect(self, expected: str) -> None:
        if self.position >= self.length or self.expression[self.position] != expected:
            self._syntax(f"expected {expected!r}", self.position)
        self.position += 1


def parse_path(expression: str, *, limits: PathLimits | None = None) -> ParsedPath:
    """Parse a JSONPath-lite expression into an immutable compiled form."""

    if not isinstance(expression, str):
        raise TypeError("JSONPath expression must be a string")
    return _PathParser(expression, limits or PathLimits()).parse()


def _format_concrete_path(parts: Sequence[str | int]) -> str:
    output = "$"
    for part in parts:
        if isinstance(part, int):
            output += f"[{part}]"
        elif _PLAIN_FIELD_PATTERN.fullmatch(part):
            output += f".{part}"
        else:
            output += f"[{json.dumps(part, ensure_ascii=False)}]"
    return output


@dataclass(slots=True)
class _EvalState:
    limits: PathLimits
    matches: int = 0
    nodes: int = 0

    def visit(self) -> None:
        self.nodes += 1
        if self.nodes > self.limits.max_nodes:
            raise PathLimitError(
                f"JSONPath evaluation exceeds node limit {self.limits.max_nodes}",
                details={"max_nodes": self.limits.max_nodes},
            )

    def match(self) -> None:
        self.matches += 1
        if self.matches > self.limits.max_matches:
            raise PathLimitError(
                f"JSONPath evaluation exceeds match limit {self.limits.max_matches}",
                details={"max_matches": self.limits.max_matches},
            )


def _json_equal(left: Any, right: Any) -> bool:
    if (
        isinstance(left, (int, float))
        and not isinstance(left, bool)
        and isinstance(right, (int, float))
        and not isinstance(right, bool)
    ):
        return left == right
    if type(left) is not type(right):
        return False
    try:
        return bool(left == right)
    except Exception:
        return False


def _resolve_filter_field(candidate: Any, field_path: tuple[str, ...]) -> Any:
    current = candidate
    for field in field_path:
        if not isinstance(current, Mapping) or field not in current:
            return _MISSING
        current = current[field]
    return current


def _matches_filter(candidate: Any, selector: _Filter) -> bool:
    actual = _resolve_filter_field(candidate, selector.field_path)
    if selector.operator == "exists":
        return actual is not _MISSING
    if actual is _MISSING:
        return False
    expected = selector.expected
    if selector.operator == "==":
        return _json_equal(actual, expected)
    if selector.operator == "!=":
        return not _json_equal(actual, expected)
    if isinstance(actual, bool) or isinstance(expected, bool):
        return False
    if isinstance(actual, (int, float)) and isinstance(expected, (int, float)):
        left: Any = actual
        right: Any = expected
    elif isinstance(actual, str) and isinstance(expected, str):
        left = actual
        right = expected
    else:
        return False
    if selector.operator == "<":
        return left < right
    if selector.operator == "<=":
        return left <= right
    if selector.operator == ">":
        return left > right
    return left >= right


def _walk_recursive(
    value: Any,
    path: tuple[str | int, ...],
    depth: int,
    state: _EvalState,
) -> list[tuple[Any, tuple[str | int, ...]]]:
    if depth > state.limits.max_depth:
        raise PathLimitError(
            f"JSONPath traversal exceeds maximum depth {state.limits.max_depth}",
            details={"max_depth": state.limits.max_depth},
        )
    state.visit()
    output: list[tuple[Any, tuple[str | int, ...]]] = [(value, path)]
    if isinstance(value, Mapping):
        for key, child in value.items():
            if isinstance(key, str):
                output.extend(_walk_recursive(child, path + (key,), depth + 1, state))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            output.extend(_walk_recursive(child, path + (index,), depth + 1, state))
    return output


def _apply_selector(
    nodes: list[tuple[Any, tuple[str | int, ...]]],
    selector: _Selector,
    state: _EvalState,
) -> list[tuple[Any, tuple[str | int, ...]]]:
    output: list[tuple[Any, tuple[str | int, ...]]] = []
    if isinstance(selector, _Field):
        for node, path in nodes:
            state.visit()
            if isinstance(node, Mapping) and selector.name in node:
                state.match()
                output.append((node[selector.name], path + (selector.name,)))
    elif isinstance(selector, _Index):
        for node, path in nodes:
            state.visit()
            if not isinstance(node, list):
                continue
            index = selector.index
            if index < 0:
                index += len(node)
            if 0 <= index < len(node):
                state.match()
                output.append((node[index], path + (index,)))
    elif isinstance(selector, _Slice):
        for node, path in nodes:
            state.visit()
            if not isinstance(node, list):
                continue
            for index in range(*slice(selector.start, selector.stop, selector.step).indices(len(node))):
                state.match()
                output.append((node[index], path + (index,)))
    elif isinstance(selector, _Wildcard):
        for node, path in nodes:
            state.visit()
            if isinstance(node, Mapping):
                for key, child in node.items():
                    if isinstance(key, str):
                        state.match()
                        output.append((child, path + (key,)))
            elif isinstance(node, list):
                for index, child in enumerate(node):
                    state.match()
                    output.append((child, path + (index,)))
    elif isinstance(selector, _Recursive):
        for node, path in nodes:
            for child, child_path in _walk_recursive(node, path, 0, state):
                state.match()
                output.append((child, child_path))
    elif isinstance(selector, _Filter):
        for node, path in nodes:
            state.visit()
            if isinstance(node, list):
                candidates = [(child, path + (index,)) for index, child in enumerate(node)]
            elif isinstance(node, Mapping):
                candidates = [
                    (child, path + (key,))
                    for key, child in node.items()
                    if isinstance(key, str)
                ]
            else:
                candidates = []
            for child, child_path in candidates:
                if _matches_filter(child, selector):
                    state.match()
                    output.append((child, child_path))
    elif isinstance(selector, _Union):
        for node, path in nodes:
            seen: set[tuple[str | int, ...]] = set()
            for union_item in selector.selectors:
                state.visit()
                child: Any = _MISSING
                child_path: tuple[str | int, ...]
                if isinstance(union_item, _Field):
                    if isinstance(node, Mapping) and union_item.name in node:
                        child = node[union_item.name]
                        child_path = path + (union_item.name,)
                    else:
                        continue
                else:
                    if not isinstance(node, list):
                        continue
                    index = union_item.index
                    if index < 0:
                        index += len(node)
                    if not 0 <= index < len(node):
                        continue
                    child = node[index]
                    child_path = path + (index,)
                if child_path in seen:
                    continue
                seen.add(child_path)
                state.match()
                output.append((child, child_path))
    return output


def evaluate(
    value: Any,
    expression: str | ParsedPath,
    *,
    limits: PathLimits | None = None,
) -> list[tuple[str, Any]]:
    """Evaluate a JSONPath-lite expression and return concrete path matches.

    Each result is ``(path_string, selected_value)`` in traversal order. Path
    strings are themselves valid JSONPath-lite expressions and can be passed
    to :func:`set_value` or :func:`delete_value` when concrete.
    """

    resolved_limits = limits or PathLimits()
    parsed = expression if isinstance(expression, ParsedPath) else parse_path(expression, limits=resolved_limits)
    state = _EvalState(resolved_limits)
    nodes: list[tuple[Any, tuple[str | int, ...]]] = [(value, ())]
    for selector in parsed.selectors:
        nodes = _apply_selector(nodes, selector, state)
        if not nodes:
            break
    return [(_format_concrete_path(path), node) for node, path in nodes]


def find_first(
    value: Any,
    expression: str | ParsedPath,
    default: Any = None,
    *,
    limits: PathLimits | None = None,
) -> Any:
    """Return the first match for a path, or ``default`` when nothing matches."""

    matches = evaluate(value, expression, limits=limits)
    return matches[0][1] if matches else default


def _concrete_selectors(
    parsed: ParsedPath,
    *,
    for_write: bool,
) -> tuple[_Field | _Index, ...]:
    output: list[_Field | _Index] = []
    for selector in parsed.selectors:
        if isinstance(selector, (_Field, _Index)):
            output.append(selector)
            continue
        if isinstance(selector, _Union):
            raise PathEvaluationError(
                "concrete path operations do not accept unions",
                details={"expression": parsed.expression},
            )
        raise PathEvaluationError(
            "concrete path operations accept only field and index selectors",
            details={"expression": parsed.expression, "selector": type(selector).__name__},
        )
    if for_write:
        for selector in output:
            if isinstance(selector, _Field) and not is_safe_key(selector.name):
                raise PathSecurityError(
                    f"Refusing unsafe mapping key {selector.name!r}",
                    expression=parsed.expression,
                    position=0,
                    details={"key": selector.name},
                )
    return tuple(output)


def concrete_parts(
    expression: str | ParsedPath,
    *,
    for_write: bool = False,
    limits: PathLimits | None = None,
) -> tuple[str | int, ...]:
    """Return concrete field/index parts for a non-multi-value path.

    Wildcards, filters, recursive descent, slices, and unions are rejected.
    When ``for_write`` is true, prototype-pollution and dunder keys are
    rejected with :class:`PathSecurityError`.
    """

    resolved_limits = limits or PathLimits()
    parsed = (
        expression
        if isinstance(expression, ParsedPath)
        else parse_path(expression, limits=resolved_limits)
    )
    selectors = _concrete_selectors(parsed, for_write=for_write)
    return tuple(
        selector.name if isinstance(selector, _Field) else selector.index
        for selector in selectors
    )


def _normalize_list_index(index: int, length: int, *, create_missing: bool) -> int:
    if index < 0:
        normalized = length + index
        if normalized < 0:
            raise PathEvaluationError(
                f"Array index {index} is out of range",
                details={"index": index, "length": length},
            )
        return normalized
    if index >= length:
        if not create_missing:
            raise PathEvaluationError(
                f"Array index {index} is out of range",
                details={"index": index, "length": length},
            )
        return index
    return index


def set_value(
    root: Any,
    expression: str | ParsedPath,
    value: Any,
    *,
    create_missing: bool = True,
    limits: PathLimits | None = None,
) -> Any:
    """Set a value at a concrete path and return ``root``.

    Missing dictionaries are created when ``create_missing`` is true. Existing
    dictionaries and lists are mutated in place; assigning the root path ``$``
    returns ``value``. Prototype-pollution and dunder keys are always refused.
    """

    resolved_limits = limits or PathLimits()
    parsed = expression if isinstance(expression, ParsedPath) else parse_path(expression, limits=resolved_limits)
    selectors = _concrete_selectors(parsed, for_write=True)
    if not selectors:
        return value
    if root is None and create_missing and isinstance(selectors[0], _Field):
        root = {}
    if not isinstance(root, (dict, list)):
        raise PathEvaluationError(
            "Root value must be a dict or list for concrete assignment",
            details={"expression": parsed.expression, "root_type": type(root).__name__},
        )
    current = root
    for position, selector in enumerate(selectors[:-1]):
        next_selector = selectors[position + 1]
        if isinstance(selector, _Field):
            if not isinstance(current, dict):
                raise PathEvaluationError(
                    f"Cannot select field {selector.name!r} from {type(current).__name__}",
                    details={"expression": parsed.expression, "key": selector.name},
                )
            if selector.name not in current:
                if not create_missing:
                    raise PathNotFoundError(
                        f"Intermediate key {selector.name!r} does not exist",
                        details={"expression": parsed.expression, "key": selector.name},
                    )
                current[selector.name] = [] if isinstance(next_selector, _Index) else {}
            child = current[selector.name]
            if isinstance(next_selector, _Field) and not isinstance(child, dict):
                if not create_missing:
                    raise PathEvaluationError(
                        f"Intermediate value at {selector.name!r} is not a dict",
                        details={"expression": parsed.expression, "key": selector.name},
                    )
                child = {}
                current[selector.name] = child
            elif isinstance(next_selector, _Index) and not isinstance(child, list):
                if not create_missing:
                    raise PathEvaluationError(
                        f"Intermediate value at {selector.name!r} is not a list",
                        details={"expression": parsed.expression, "key": selector.name},
                    )
                child = []
                current[selector.name] = child
            current = child
        else:
            if not isinstance(current, list):
                raise PathEvaluationError(
                    f"Cannot select array index {selector.index} from {type(current).__name__}",
                    details={"expression": parsed.expression, "index": selector.index},
                )
            index = _normalize_list_index(selector.index, len(current), create_missing=create_missing)
            if index >= len(current):
                current.extend([None] * (index + 1 - len(current)))
            child = current[index]
            if isinstance(next_selector, _Field) and not isinstance(child, dict):
                if not create_missing:
                    raise PathEvaluationError(
                        f"Intermediate array value at {index} is not a dict",
                        details={"expression": parsed.expression, "index": index},
                    )
                child = {}
                current[index] = child
            elif isinstance(next_selector, _Index) and not isinstance(child, list):
                if not create_missing:
                    raise PathEvaluationError(
                        f"Intermediate array value at {index} is not a list",
                        details={"expression": parsed.expression, "index": index},
                    )
                child = []
                current[index] = child
            current = child
    final = selectors[-1]
    if isinstance(final, _Field):
        if not isinstance(current, dict):
            raise PathEvaluationError(
                f"Cannot set field {final.name!r} on {type(current).__name__}",
                details={"expression": parsed.expression, "key": final.name},
            )
        current[final.name] = value
    else:
        if not isinstance(current, list):
            raise PathEvaluationError(
                f"Cannot set array index {final.index} on {type(current).__name__}",
                details={"expression": parsed.expression, "index": final.index},
            )
        index = _normalize_list_index(final.index, len(current), create_missing=create_missing)
        if index >= len(current):
            current.extend([None] * (index + 1 - len(current)))
        current[index] = value
    return root


def delete_value(
    root: Any,
    expression: str | ParsedPath,
    *,
    missing_ok: bool = False,
    limits: PathLimits | None = None,
) -> Any:
    """Delete a concrete path from a mutable root and return ``root``."""

    resolved_limits = limits or PathLimits()
    parsed = expression if isinstance(expression, ParsedPath) else parse_path(expression, limits=resolved_limits)
    selectors = _concrete_selectors(parsed, for_write=True)
    if not selectors:
        raise PathEvaluationError("Cannot delete the root value", details={"expression": parsed.expression})
    if not isinstance(root, (dict, list)):
        raise PathEvaluationError(
            "Root value must be a dict or list for concrete deletion",
            details={"expression": parsed.expression, "root_type": type(root).__name__},
        )
    current: Any = root
    for selector in selectors[:-1]:
        if isinstance(selector, _Field):
            if not isinstance(current, dict) or selector.name not in current:
                if missing_ok:
                    return root
                raise PathNotFoundError(
                    f"Path {parsed.expression!r} does not exist",
                    details={"expression": parsed.expression, "key": selector.name},
                )
            current = current[selector.name]
        else:
            if not isinstance(current, list):
                if missing_ok:
                    return root
                raise PathNotFoundError(
                    f"Path {parsed.expression!r} does not exist",
                    details={"expression": parsed.expression, "index": selector.index},
                )
            index = selector.index + len(current) if selector.index < 0 else selector.index
            if not 0 <= index < len(current):
                if missing_ok:
                    return root
                raise PathNotFoundError(
                    f"Path {parsed.expression!r} does not exist",
                    details={"expression": parsed.expression, "index": selector.index},
                )
            current = current[index]
    final = selectors[-1]
    if isinstance(final, _Field):
        if not isinstance(current, dict) or final.name not in current:
            if missing_ok:
                return root
            raise PathNotFoundError(
                f"Path {parsed.expression!r} does not exist",
                details={"expression": parsed.expression, "key": final.name},
            )
        del current[final.name]
    else:
        if not isinstance(current, list):
            if missing_ok:
                return root
            raise PathNotFoundError(
                f"Path {parsed.expression!r} does not exist",
                details={"expression": parsed.expression, "index": final.index},
            )
        index = final.index + len(current) if final.index < 0 else final.index
        if not 0 <= index < len(current):
            if missing_ok:
                return root
            raise PathNotFoundError(
                f"Path {parsed.expression!r} does not exist",
                details={"expression": parsed.expression, "index": final.index},
            )
        del current[index]
    return root


__all__ = [
    "DEFAULT_MAX_DEPTH",
    "DEFAULT_MAX_EXPRESSION_LENGTH",
    "DEFAULT_MAX_MATCHES",
    "DEFAULT_MAX_NODES",
    "DEFAULT_MAX_SEGMENTS",
    "ParsedPath",
    "PathLimits",
    "concrete_parts",
    "delete_value",
    "evaluate",
    "find_first",
    "is_safe_key",
    "parse_path",
    "set_value",
]
